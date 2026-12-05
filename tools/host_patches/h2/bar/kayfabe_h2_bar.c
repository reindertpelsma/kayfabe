// SPDX-License-Identifier: GPL-2.0-only
// ABOUTME: Expose one demand-mapped PCI BAR through the Linux VFIO mdev API.
// ABOUTME: Let a controller switch kernel-owned pages and revoke them on close.
#include <linux/atomic.h>
#include <linux/fs.h>
#include <linux/mdev.h>
#include <linux/miscdevice.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/pci.h>
#include <linux/srcu.h>
#include <linux/uaccess.h>
#include <linux/unaligned.h>
#include <linux/vfio.h>

#define H2_NAME "kayfabe_h2_bar"
#define H2_DEVICE_ID 0xf2a0
#define H2_BAR_OFFSET PAGE_SIZE
#define H2_PAGES 3

struct h2_bar {
	struct vfio_device vdev;
	struct miscdevice control;
	struct mutex control_lock;
	struct mutex config_lock;
	struct srcu_struct bar_srcu;
	struct page *pages[H2_PAGES];
	struct page __rcu *bar_page;
	atomic64_t faults;
	atomic64_t reads;
	bool controller_open;
	bool removed;
	u8 config[PCI_CFG_SPACE_SIZE];
};

static atomic_t available = ATOMIC_INIT(1);

static struct h2_bar *to_h2_bar(struct vfio_device *vdev)
{
	return container_of(vdev, struct h2_bar, vdev);
}

/* The controller serializes switches. A fault never waits for the controller. */
static void h2_select_page(struct h2_bar *bar, unsigned int slot)
{
	rcu_assign_pointer(bar->bar_page, bar->pages[slot]);
	/*
	 * Drain faults that could still install the old page before revoking
	 * the device's PTEs and the KVM mappings that mirror them.
	 */
	synchronize_srcu(&bar->bar_srcu);
	unmap_mapping_range(bar->vdev.inode->i_mapping, H2_BAR_OFFSET,
			    PAGE_SIZE, 1);
	pr_info(H2_NAME ": slot=%u faults=%lld bar_reads=%lld\n", slot,
		atomic64_read(&bar->faults), atomic64_read(&bar->reads));
}

static vm_fault_t h2_fault(struct vm_fault *vmf)
{
	struct h2_bar *bar = vmf->vma->vm_private_data;
	vm_fault_t ret;
	int index;

	atomic64_inc(&bar->faults);
	index = srcu_read_lock(&bar->bar_srcu);
	ret = vmf_insert_page(vmf->vma, vmf->address,
			      srcu_dereference(bar->bar_page, &bar->bar_srcu));
	srcu_read_unlock(&bar->bar_srcu, index);
	return ret;
}

static const struct vm_operations_struct h2_vm_ops = {
	.fault = h2_fault,
};

static int h2_mmap(struct vfio_device *vdev, struct vm_area_struct *vma)
{
	/* VFIO gives both device FD interfaces this per-device mapping. */
	if (vma->vm_file->f_mapping != vdev->inode->i_mapping)
		return -EINVAL;
	if (vma->vm_pgoff != (H2_BAR_OFFSET >> PAGE_SHIFT) ||
	    vma->vm_end - vma->vm_start != PAGE_SIZE ||
	    !(vma->vm_flags & VM_SHARED) || (vma->vm_flags & VM_WRITE))
		return -EINVAL;

	vm_flags_clear(vma, VM_MAYWRITE);
	vm_flags_set(vma, VM_MIXEDMAP | VM_DONTEXPAND | VM_DONTDUMP);
	vma->vm_ops = &h2_vm_ops;
	vma->vm_private_data = to_h2_bar(vdev);
	return 0;
}

static int h2_control_open(struct inode *inode, struct file *file)
{
	struct h2_bar *bar = container_of(file->private_data, struct h2_bar,
					 control);
	int ret = 0;

	mutex_lock(&bar->control_lock);
	if (bar->removed) {
		ret = -ENODEV;
	} else if (bar->controller_open) {
		ret = -EBUSY;
	} else {
		get_device(&bar->vdev.device);
		bar->controller_open = true;
		file->private_data = bar;
		nonseekable_open(inode, file);
	}
	mutex_unlock(&bar->control_lock);
	return ret;
}

static ssize_t h2_control_write(struct file *file, const char __user *buf,
				size_t count, loff_t *pos)
{
	struct h2_bar *bar = file->private_data;
	ssize_t ret = count;
	char slot;

	if (count != 1)
		return -EINVAL;
	if (get_user(slot, buf))
		return -EFAULT;
	if (slot != '1' && slot != '2')
		return -EINVAL;

	mutex_lock(&bar->control_lock);
	if (bar->removed)
		ret = -ENODEV;
	else
		h2_select_page(bar, slot - '0');
	mutex_unlock(&bar->control_lock);
	return ret;
}

static int h2_control_release(struct inode *inode, struct file *file)
{
	struct h2_bar *bar = file->private_data;

	mutex_lock(&bar->control_lock);
	if (!bar->removed)
		h2_select_page(bar, 0);
	bar->controller_open = false;
	mutex_unlock(&bar->control_lock);
	put_device(&bar->vdev.device);
	return 0;
}

static const struct file_operations h2_control_ops = {
	.owner = THIS_MODULE,
	.open = h2_control_open,
	.write = h2_control_write,
	.release = h2_control_release,
};

static ssize_t h2_read(struct vfio_device *vdev, char __user *buf,
		       size_t count, loff_t *pos)
{
	struct h2_bar *bar = to_h2_bar(vdev);
	ssize_t ret;

	if (*pos >= H2_BAR_OFFSET && *pos < H2_BAR_OFFSET + PAGE_SIZE) {
		struct page *page;
		loff_t offset = *pos - H2_BAR_OFFSET;

		atomic64_inc(&bar->reads);
		/* Every page stays allocated for the duration of this device FD. */
		page = rcu_access_pointer(bar->bar_page);
		ret = simple_read_from_buffer(buf, count, &offset,
					      page_address(page), PAGE_SIZE);
		if (ret > 0)
			*pos += ret;
		return ret;
	}

	mutex_lock(&bar->config_lock);
	ret = simple_read_from_buffer(buf, count, pos, bar->config,
				      sizeof(bar->config));
	mutex_unlock(&bar->config_lock);
	return ret;
}

static ssize_t h2_write(struct vfio_device *vdev, const char __user *buf,
			size_t count, loff_t *pos)
{
	struct h2_bar *bar = to_h2_bar(vdev);
	u8 data[PCI_CFG_SPACE_SIZE];
	size_t offset;
	size_t i;
	u32 addr;

	if (*pos < 0 || *pos >= sizeof(data) || count > sizeof(data) - *pos)
		return -EINVAL;
	if (copy_from_user(data, buf, count))
		return -EFAULT;

	mutex_lock(&bar->config_lock);
	for (i = 0; i < count; i++) {
		offset = *pos + i;
		if ((offset >= PCI_COMMAND && offset < PCI_COMMAND + 2) ||
		    (offset >= PCI_BASE_ADDRESS_1 && offset < PCI_BASE_ADDRESS_1 + 4))
			bar->config[offset] = data[i];
	}
	put_unaligned_le16(get_unaligned_le16(bar->config + PCI_COMMAND) &
			   (PCI_COMMAND_MEMORY | PCI_COMMAND_INTX_DISABLE),
			   bar->config + PCI_COMMAND);
	addr = get_unaligned_le32(bar->config + PCI_BASE_ADDRESS_1);
	put_unaligned_le32(addr & PAGE_MASK, bar->config + PCI_BASE_ADDRESS_1);
	mutex_unlock(&bar->config_lock);
	*pos += count;
	return count;
}

static long h2_ioctl(struct vfio_device *vdev, unsigned int cmd,
		     unsigned long arg)
{
	void __user *user = (void __user *)arg;

	switch (cmd) {
	case VFIO_DEVICE_GET_INFO: {
		struct vfio_device_info info = {};
		size_t size = offsetofend(struct vfio_device_info, num_irqs);

		if (get_user(info.argsz, (u32 __user *)user))
			return -EFAULT;
		if (info.argsz < size)
			return -EINVAL;
		info.flags = VFIO_DEVICE_FLAGS_PCI;
		info.num_regions = VFIO_PCI_NUM_REGIONS;
		info.num_irqs = VFIO_PCI_NUM_IRQS;
		return copy_to_user(user, &info, size) ? -EFAULT : 0;
	}
	case VFIO_DEVICE_GET_IRQ_INFO: {
		struct vfio_irq_info info;

		if (copy_from_user(&info, user, sizeof(info)))
			return -EFAULT;
		if (info.argsz < sizeof(info) || info.index >= VFIO_PCI_NUM_IRQS)
			return -EINVAL;
		info.flags = 0;
		info.count = 0;
		return copy_to_user(user, &info, sizeof(info)) ? -EFAULT : 0;
	}
	default:
		return -ENOTTY;
	}
}

static int h2_region_info(struct vfio_device *vdev,
			  struct vfio_region_info *info,
			  struct vfio_info_cap *caps)
{
	if (info->index >= VFIO_PCI_NUM_REGIONS)
		return -EINVAL;

	info->flags = 0;
	info->size = 0;
	info->offset = 0;
	if (info->index == VFIO_PCI_CONFIG_REGION_INDEX) {
		info->flags = VFIO_REGION_INFO_FLAG_READ | VFIO_REGION_INFO_FLAG_WRITE;
		info->size = PCI_CFG_SPACE_SIZE;
	} else if (info->index == VFIO_PCI_BAR1_REGION_INDEX) {
		info->flags = VFIO_REGION_INFO_FLAG_READ | VFIO_REGION_INFO_FLAG_MMAP;
		info->size = PAGE_SIZE;
		info->offset = H2_BAR_OFFSET;
	}
	return 0;
}

static int h2_vfio_init(struct vfio_device *vdev)
{
	static const u8 values[H2_PAGES] = { 0, 0x5a, 0xa5 };
	struct h2_bar *bar = to_h2_bar(vdev);
	int slot;
	int ret;

	ret = init_srcu_struct(&bar->bar_srcu);
	if (ret)
		return ret;

	for (slot = 0; slot < H2_PAGES; slot++) {
		bar->pages[slot] = alloc_page(GFP_KERNEL);
		if (!bar->pages[slot])
			goto free_pages;
		memset(page_address(bar->pages[slot]), values[slot], PAGE_SIZE);
	}
	RCU_INIT_POINTER(bar->bar_page, bar->pages[0]);
	mutex_init(&bar->control_lock);
	mutex_init(&bar->config_lock);
	put_unaligned_le16(PCI_VENDOR_ID_REDHAT, bar->config + PCI_VENDOR_ID);
	put_unaligned_le16(H2_DEVICE_ID, bar->config + PCI_DEVICE_ID);
	put_unaligned_le16(PCI_CLASS_OTHERS, bar->config + PCI_CLASS_DEVICE);
	return 0;

free_pages:
	while (slot)
		__free_page(bar->pages[--slot]);
	cleanup_srcu_struct(&bar->bar_srcu);
	return -ENOMEM;
}

static void h2_vfio_release(struct vfio_device *vdev)
{
	struct h2_bar *bar = to_h2_bar(vdev);
	int slot;

	cleanup_srcu_struct(&bar->bar_srcu);
	for (slot = 0; slot < H2_PAGES; slot++)
		__free_page(bar->pages[slot]);
}

static const struct vfio_device_ops h2_vfio_ops = {
	.init = h2_vfio_init,
	.release = h2_vfio_release,
	.ioctl = h2_ioctl,
	.read = h2_read,
	.write = h2_write,
	.mmap = h2_mmap,
	.get_region_info_caps = h2_region_info,
	.bind_iommufd = vfio_iommufd_emulated_bind,
	.unbind_iommufd = vfio_iommufd_emulated_unbind,
	.attach_ioas = vfio_iommufd_emulated_attach_ioas,
	.detach_ioas = vfio_iommufd_emulated_detach_ioas,
};

static int h2_probe(struct mdev_device *mdev)
{
	struct h2_bar *bar;
	int ret;

	if (atomic_dec_if_positive(&available) < 0)
		return -ENOSPC;
	bar = vfio_alloc_device(h2_bar, vdev, &mdev->dev, &h2_vfio_ops);
	if (IS_ERR(bar)) {
		ret = PTR_ERR(bar);
		goto restore_available;
	}
	ret = vfio_register_emulated_iommu_dev(&bar->vdev);
	if (ret)
		goto put_vfio;

	bar->control = (struct miscdevice) {
		.minor = MISC_DYNAMIC_MINOR,
		.name = H2_NAME,
		.fops = &h2_control_ops,
		.mode = 0600,
		.parent = &mdev->dev,
	};
	ret = misc_register(&bar->control);
	if (ret)
		goto unregister_vfio;

	dev_set_drvdata(&mdev->dev, bar);
	return 0;

unregister_vfio:
	vfio_unregister_group_dev(&bar->vdev);
put_vfio:
	vfio_put_device(&bar->vdev);
restore_available:
	atomic_inc(&available);
	return ret;
}

static void h2_remove(struct mdev_device *mdev)
{
	struct h2_bar *bar = dev_get_drvdata(&mdev->dev);

	misc_deregister(&bar->control);
	mutex_lock(&bar->control_lock);
	h2_select_page(bar, 0);
	bar->removed = true;
	mutex_unlock(&bar->control_lock);
	vfio_unregister_group_dev(&bar->vdev);
	vfio_put_device(&bar->vdev);
	atomic_inc(&available);
}

static unsigned int h2_available(struct mdev_type *type)
{
	return atomic_read(&available);
}

static struct mdev_driver h2_driver = {
	.device_api = VFIO_DEVICE_API_PCI_STRING,
	.driver = {
		.name = H2_NAME,
		.owner = THIS_MODULE,
		.mod_name = KBUILD_MODNAME,
	},
	.probe = h2_probe,
	.remove = h2_remove,
	.get_available = h2_available,
};

static struct mdev_type h2_type = {
	.sysfs_name = "page",
	.pretty_name = "Kayfabe H2 BAR page test",
};

static struct mdev_type *h2_types[] = { &h2_type };
static struct mdev_parent h2_parent;
static struct device *h2_root;

static int __init h2_init(void)
{
	int ret;

	ret = mdev_register_driver(&h2_driver);
	if (ret)
		return ret;

	h2_root = root_device_register(H2_NAME);
	if (IS_ERR(h2_root)) {
		ret = PTR_ERR(h2_root);
		goto unregister_driver;
	}

	ret = mdev_register_parent(&h2_parent, h2_root, &h2_driver,
				   h2_types, ARRAY_SIZE(h2_types));
	if (ret)
		goto unregister_root;
	return 0;

unregister_root:
	root_device_unregister(h2_root);
unregister_driver:
	mdev_unregister_driver(&h2_driver);
	return ret;
}

static void __exit h2_exit(void)
{
	mdev_unregister_parent(&h2_parent);
	root_device_unregister(h2_root);
	mdev_unregister_driver(&h2_driver);
}

module_init(h2_init);
module_exit(h2_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Kayfabe H2 BAR remapping experiment");
