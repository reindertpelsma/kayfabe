// SPDX-License-Identifier: GPL-2.0-only
// ABOUTME: Expose one demand-mapped PCI BAR through the Linux VFIO mdev API.
// ABOUTME: Let a controller switch kernel-owned pages and revoke them on close.
#include <linux/atomic.h>
#include <linux/kdev_t.h>
#include <linux/kfifo.h>
#include <linux/fs.h>
#include <linux/iommu.h>
#include <linux/mdev.h>
#include <linux/miscdevice.h>
#include <linux/eventfd.h>
#include <linux/mm.h>
#include <linux/mmu_notifier.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/pci.h>
#include <linux/sizes.h>
#include <linux/srcu.h>
#include <linux/uaccess.h>
#include <linux/unaligned.h>
#include <linux/uuid.h>
#include <linux/vfio.h>
#include <linux/vmalloc.h>

#define H2_NAME "kayfabe_h2_bar"
#define H2_DEVICE_COUNT 2
#define H2_DEVICE_ID 0xf2a0
#define H2_BAR_OFFSET PAGE_SIZE
#define H2_DOORBELL_OFFSET (2 * PAGE_SIZE)
#define H2_REGISTER_OFFSET SZ_128M
#define H2_REGISTER_QUEUE_DEPTH 1024
#define H2_WRITEBACK_RULES 3
#define H2_REGISTER_READY _IOW('K', 0x23, struct h2_register_config)
#define H2_MSIX_OFFSET (3 * PAGE_SIZE)
#define H2_MSIX_CAP 0x40
#define H2_MSIX_VECTORS 32
#define H2_MSIX_SIZE (2 * PAGE_SIZE)
#define H2_BIND_IRQ _IOW('K', 0x22, struct h2_irq_binding)
#define H2_PAGES 4
#define H2_DOORBELL_PAGE 3
#define H2_PIN_DMA_PAGE _IOW('K', 0x20, __u64)
#define H2_MAP_GPU_PAGE _IOW('K', 0x21, __u64)
#define H2_NVIDIA_MAJOR 195
#define H2_NVIDIA_CTL_MINOR 255

struct h2_writeback_rule {
	__u32 offset;
	__u32 preserve;
	__u32 fixed;
};

struct h2_register_config {
	__u32 bytes;
	__u32 count;
	struct h2_writeback_rule rules[H2_WRITEBACK_RULES];
};

struct h2_writeback {
	struct h2_writeback_rule rule;
	u32 value;
	unsigned int pending;
};

struct h2_register_write {
	__u32 offset;
	__u32 width;
	__u64 value;
};

struct h2_irq_binding {
	__u32 vector;
	__s32 fd;
};

struct h2_gpu_view {
	struct mmu_interval_notifier interval;
	struct h2_bar *bar;
	spinlock_t lock;
	unsigned long pfn;
	pgprot_t prot;
	bool valid;
};

struct h2_bar {
	struct vfio_device vdev;
	struct miscdevice control;
	char control_name[sizeof(H2_NAME) + UUID_STRING_LEN + 1];
	struct mutex control_lock;
	struct mutex config_lock;
	struct mutex register_reader;
	spinlock_t register_lock;
	wait_queue_head_t register_wait;
	DECLARE_KFIFO(register_writes, struct h2_register_write, H2_REGISTER_QUEUE_DEPTH);
	void *register_shadow;
	struct h2_writeback writebacks[H2_WRITEBACK_RULES];
	unsigned int writeback_count;
	struct h2_writeback *inflight_writeback;
	bool register_started;
	bool register_ready;
	bool register_failed;
	struct mutex irq_lock;
	struct eventfd_ctx *irqs[H2_MSIX_VECTORS];
	struct virqfd *irq_sources[H2_MSIX_VECTORS];
	unsigned long irq_bindings;
	struct srcu_struct bar_srcu;
	struct page *pages[H2_PAGES];
	struct page __rcu *bar_page;
	struct page __rcu *dma_page;
	struct h2_gpu_view __rcu *gpu_view;
	struct address_space *control_mapping;
	dma_addr_t dma_iova;
	atomic64_t faults;
	atomic64_t reads;
	atomic64_t doorbell_writes;
	atomic64_t doorbell_reads;
	atomic64_t doorbell_faults;
	atomic64_t ioeventfd_requests;
	bool controller_open;
	bool removed;
	u8 config[PCI_CFG_SPACE_SIZE];
};

static atomic_t available = ATOMIC_INIT(H2_DEVICE_COUNT);
static bool mapped_doorbell;
module_param(mapped_doorbell, bool, 0400);
static unsigned int register_bytes;
module_param(register_bytes, uint, 0400);

static struct h2_bar *to_h2_bar(struct vfio_device *vdev)
{
	return container_of(vdev, struct h2_bar, vdev);
}

static void h2_zap_bar(struct h2_bar *bar)
{
	/*
	 * Drain faults that could still install the old page before revoking
	 * the device's PTEs and the KVM mappings that mirror them.
	 */
	synchronize_srcu(&bar->bar_srcu);
	unmap_mapping_range(bar->vdev.inode->i_mapping, H2_BAR_OFFSET,
			    PAGE_SIZE, 1);
}

static bool h2_gpu_invalidate(struct mmu_interval_notifier *interval,
			     const struct mmu_notifier_range *range,
			     unsigned long seq)
{
	struct h2_gpu_view *view = container_of(interval, struct h2_gpu_view,
					       interval);

	if (!mmu_notifier_range_blockable(range))
		return false;
	spin_lock(&view->lock);
	mmu_interval_set_seq(interval, seq);
	WRITE_ONCE(view->valid, false);
	spin_unlock(&view->lock);
	h2_zap_bar(view->bar);
	pr_info(H2_NAME ": revoked source GPU mapping\n");
	return true;
}

static const struct mmu_interval_notifier_ops h2_gpu_interval_ops = {
	.invalidate = h2_gpu_invalidate,
};

/* Only the controller changes the active view. The notifier can revoke it. */
static void h2_set_gpu_view(struct h2_bar *bar, struct h2_gpu_view *view)
{
	struct h2_gpu_view *old = rcu_access_pointer(bar->gpu_view);

	rcu_assign_pointer(bar->gpu_view, view);
	h2_zap_bar(bar);
	if (old) {
		mmu_interval_notifier_remove(&old->interval);
		kfree(old);
	}
}

static int h2_gpu_source(struct h2_gpu_view *view, unsigned long address)
{
	struct mm_struct *mm = current->mm;
	struct follow_pfnmap_args args = { .address = address };
	struct vm_area_struct *vma;
	unsigned long seq;
	dev_t source;
	int ret = -EINVAL;

	seq = mmu_interval_read_begin(&view->interval);
	mmap_read_lock(mm);
	vma = vma_lookup(mm, address);
	if (!vma || !vma->vm_file || address + PAGE_SIZE > vma->vm_end ||
	    !(vma->vm_flags & VM_PFNMAP))
		goto out;
	source = file_inode(vma->vm_file)->i_rdev;
	if (!S_ISCHR(file_inode(vma->vm_file)->i_mode) ||
	    MAJOR(source) != H2_NVIDIA_MAJOR || MINOR(source) >= H2_NVIDIA_CTL_MINOR)
		goto out;
	args.vma = vma;
	ret = follow_pfnmap_start(&args);
	if (ret)
		goto out;

	spin_lock(&view->lock);
	if (mmu_interval_read_retry(&view->interval, seq)) {
		ret = -EAGAIN;
	} else if (!args.special || pfn_valid(args.pfn)) {
		ret = -EINVAL;
	} else {
		view->pfn = args.pfn;
		view->prot = args.pgprot;
		WRITE_ONCE(view->valid, true);
	}
	spin_unlock(&view->lock);
	follow_pfnmap_end(&args);
out:
	mmap_read_unlock(mm);
	return ret;
}

static int h2_map_gpu_page(struct h2_bar *bar, u64 address)
{
	struct h2_gpu_view *view;
	int ret;

	if (!current->mm || !IS_ALIGNED(address, PAGE_SIZE) ||
	    address > TASK_SIZE - PAGE_SIZE)
		return -EINVAL;

	view = kzalloc(sizeof(*view), GFP_KERNEL);
	if (!view)
		return -ENOMEM;
	view->bar = bar;
	spin_lock_init(&view->lock);
	ret = mmu_interval_notifier_insert(&view->interval, current->mm, address,
					  PAGE_SIZE, &h2_gpu_interval_ops);
	if (ret)
		goto free_view;
	ret = h2_gpu_source(view, address);
	if (ret) {
		mmu_interval_notifier_remove(&view->interval);
		goto free_view;
	}

	h2_set_gpu_view(bar, view);
	pr_info(H2_NAME ": exposed one controller-owned NVIDIA page in BAR1\n");
	return 0;

free_view:
	kfree(view);
	return ret;
}

/* The controller serializes switches. A fault never waits for the controller. */
static void h2_select_page(struct h2_bar *bar, unsigned int slot)
{
	rcu_assign_pointer(bar->bar_page, bar->pages[slot]);
	h2_set_gpu_view(bar, NULL);
	pr_info(H2_NAME ": slot=%u faults=%lld bar_reads=%lld\n", slot,
		atomic64_read(&bar->faults), atomic64_read(&bar->reads));
}

static pgprot_t h2_gpu_prot(pgprot_t source, pgprot_t target)
{
#ifdef CONFIG_X86
	/* Copy PAT bits only. Keep the guest VMA's access and encryption bits. */
	return __pgprot((pgprot_val(target) & ~_PAGE_CACHE_MASK) |
			(pgprot_val(source) & _PAGE_CACHE_MASK));
#else
	return pgprot_modify(source, target);
#endif
}

static vm_fault_t h2_fault(struct vm_fault *vmf)
{
	struct h2_bar *bar = vmf->vma->vm_private_data;
	struct h2_gpu_view *view;
	vm_fault_t ret;
	int index;

	atomic64_inc(&bar->faults);
	index = srcu_read_lock(&bar->bar_srcu);
	view = srcu_dereference(bar->gpu_view, &bar->bar_srcu);
	if (view && READ_ONCE(view->valid)) {
		pgprot_t prot = h2_gpu_prot(view->prot, vmf->vma->vm_page_prot);

		ret = vmf_insert_pfn_prot(vmf->vma, vmf->address, view->pfn, prot);
	} else {
		struct page *page = srcu_dereference(bar->bar_page, &bar->bar_srcu);

		ret = vmf_insert_pfn(vmf->vma, vmf->address, page_to_pfn(page));
	}
	if (ret & VM_FAULT_ERROR)
		pr_warn_ratelimited(H2_NAME ": BAR fault returned %#x\n", ret);
	srcu_read_unlock(&bar->bar_srcu, index);
	return ret;
}

static const struct vm_operations_struct h2_vm_ops = {
	.fault = h2_fault,
};

static vm_fault_t h2_doorbell_fault(struct vm_fault *vmf)
{
	struct h2_bar *bar = vmf->vma->vm_private_data;

	atomic64_inc(&bar->doorbell_faults);
	return vmf_insert_page(vmf->vma, vmf->address, bar->pages[H2_DOORBELL_PAGE]);
}

static const struct vm_operations_struct h2_doorbell_vm_ops = {
	.fault = h2_doorbell_fault,
};

static void h2_revoke_dma(struct h2_bar *bar)
{
	if (!rcu_access_pointer(bar->dma_page))
		return;

	RCU_INIT_POINTER(bar->dma_page, NULL);
	synchronize_srcu(&bar->bar_srcu);
	unmap_mapping_range(bar->control_mapping, 0, PAGE_SIZE, 1);
	vfio_unpin_pages(&bar->vdev, bar->dma_iova, 1);
	pr_info(H2_NAME ": released the VFIO DMA page\n");
}

static void h2_dma_unmap(struct vfio_device *vdev, u64 iova, u64 length)
{
	struct h2_bar *bar = to_h2_bar(vdev);

	mutex_lock(&bar->control_lock);
	if (bar->dma_iova >= iova && bar->dma_iova - iova < length)
		h2_revoke_dma(bar);
	mutex_unlock(&bar->control_lock);
}

static vm_fault_t h2_dma_fault(struct vm_fault *vmf)
{
	struct h2_bar *bar = vmf->vma->vm_private_data;
	struct page *page;
	vm_fault_t ret;
	int index;

	index = srcu_read_lock(&bar->bar_srcu);
	page = srcu_dereference(bar->dma_page, &bar->bar_srcu);
	ret = page ? vmf_insert_page(vmf->vma, vmf->address, page) : VM_FAULT_SIGBUS;
	srcu_read_unlock(&bar->bar_srcu, index);
	return ret;
}

static const struct vm_operations_struct h2_dma_vm_ops = {
	.fault = h2_dma_fault,
};

static int h2_mmap(struct vfio_device *vdev, struct vm_area_struct *vma)
{
	bool doorbell = vma->vm_pgoff == (H2_DOORBELL_OFFSET >> PAGE_SHIFT);

	/* VFIO gives both device FD interfaces this per-device mapping. */
	if (vma->vm_file->f_mapping != vdev->inode->i_mapping)
		return -EINVAL;
	if ((doorbell ? !mapped_doorbell :
	     vma->vm_pgoff != (H2_BAR_OFFSET >> PAGE_SHIFT)) ||
	    vma->vm_end - vma->vm_start != PAGE_SIZE ||
	    !(vma->vm_flags & VM_SHARED) ||
	    (!doorbell && (vma->vm_flags & VM_WRITE)))
		return -EINVAL;

	if (!doorbell)
		vm_flags_clear(vma, VM_MAYWRITE);
	vm_flags_set(vma, VM_DONTEXPAND | VM_DONTDUMP);
	vm_flags_set(vma, doorbell ? VM_MIXEDMAP : VM_PFNMAP);
	vma->vm_ops = doorbell ? &h2_doorbell_vm_ops : &h2_vm_ops;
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
		bar->register_started = false;
		bar->control_mapping = file->f_mapping;
		file->private_data = bar;
		nonseekable_open(inode, file);
	}
	mutex_unlock(&bar->control_lock);
	return ret;
}

static void h2_notify_irq(void *opaque, void *data)
{
	struct h2_bar *bar = opaque;
	unsigned long vector = (unsigned long)data;

	mutex_lock(&bar->irq_lock);
	if (bar->irqs[vector])
		eventfd_signal(bar->irqs[vector]);
	mutex_unlock(&bar->irq_lock);
}

static void h2_clear_irq_sources(struct h2_bar *bar)
{
	unsigned long vector;

	for_each_set_bit(vector, &bar->irq_bindings, H2_MSIX_VECTORS)
		vfio_virqfd_disable(&bar->irq_sources[vector]);
	bar->irq_bindings = 0;
}

static int h2_bind_irq(struct h2_bar *bar, void __user *user)
{
	struct h2_irq_binding binding;
	int ret;

	if (copy_from_user(&binding, user, sizeof(binding)))
		return -EFAULT;
	if (binding.vector >= H2_MSIX_VECTORS)
		return -EINVAL;

	mutex_lock(&bar->control_lock);
	if (bar->removed) {
		ret = -ENODEV;
	} else {
		/* A work item signals the output outside the source's eventfd wake. */
		ret = vfio_virqfd_enable(bar, NULL, h2_notify_irq,
					 (void *)(unsigned long)binding.vector,
					 &bar->irq_sources[binding.vector], binding.fd);
		if (!ret)
			__set_bit(binding.vector, &bar->irq_bindings);
	}
	mutex_unlock(&bar->control_lock);
	return ret;
}

/* Call under register_lock. */
static struct h2_writeback *h2_writeback_for(struct h2_bar *bar, u32 off)
{
	unsigned int i;

	for (i = 0; i < bar->writeback_count; i++)
		if (bar->writebacks[i].rule.offset == off)
			return &bar->writebacks[i];
	return NULL;
}

static int h2_register_start(struct h2_bar *bar, void __user *user)
{
	struct h2_register_config config;
	unsigned int i;
	int ret = 0;

	if (copy_from_user(&config, user, sizeof(config)))
		return -EFAULT;
	if (config.bytes != register_bytes || config.count > H2_WRITEBACK_RULES)
		return -EINVAL;
	for (i = 0; i < config.count; i++)
		if (!IS_ALIGNED(config.rules[i].offset, sizeof(u32)) ||
		    config.rules[i].offset >= config.bytes)
			return -EINVAL;

	mutex_lock(&bar->control_lock);
	spin_lock(&bar->register_lock);
	if (!bar->register_shadow || bar->removed)
		ret = -ENODEV;
	else if (bar->register_started)
		ret = -EBUSY;
	else {
		kfifo_reset(&bar->register_writes);
		memset(bar->writebacks, 0, sizeof(bar->writebacks));
		bar->writeback_count = config.count;
		for (i = 0; i < config.count; i++)
			bar->writebacks[i].rule = config.rules[i];
		bar->inflight_writeback = NULL;
		bar->register_failed = false;
		bar->register_started = true;
		bar->register_ready = true;
	}
	spin_unlock(&bar->register_lock);
	mutex_unlock(&bar->control_lock);
	return ret;
}

static void h2_register_stop(struct h2_bar *bar)
{
	spin_lock(&bar->register_lock);
	bar->register_ready = false;
	spin_unlock(&bar->register_lock);
	wake_up_interruptible(&bar->register_wait);
}

static long h2_control_ioctl(struct file *file, unsigned int cmd,
			    unsigned long arg)
{
	struct h2_bar *bar = file->private_data;
	struct page *page;
	u64 iova;
	int ret;

	if (cmd == H2_REGISTER_READY)
		return h2_register_start(bar, (void __user *)arg);
	if (cmd == H2_BIND_IRQ)
		return h2_bind_irq(bar, (void __user *)arg);
	if (cmd != H2_PIN_DMA_PAGE && cmd != H2_MAP_GPU_PAGE)
		return -ENOTTY;
	if (get_user(iova, (__u64 __user *)arg))
		return -EFAULT;
	if (!IS_ALIGNED(iova, PAGE_SIZE) || iova > (dma_addr_t)~0)
		return -EINVAL;

	mutex_lock(&bar->control_lock);
	if (bar->removed) {
		ret = -ENODEV;
	} else if (cmd == H2_MAP_GPU_PAGE) {
		ret = h2_map_gpu_page(bar, iova);
	} else if (rcu_access_pointer(bar->dma_page)) {
		ret = -EBUSY;
	} else {
		ret = vfio_pin_pages(&bar->vdev, iova, 1, IOMMU_READ | IOMMU_WRITE,
				     &page);
		if (ret == 1 && PageAnon(page)) {
			pr_info(H2_NAME ": anonymous guest RAM cannot be inserted into the controller VMA\n");
			vfio_unpin_pages(&bar->vdev, iova, 1);
			ret = -EOPNOTSUPP;
		} else if (ret == 1) {
			bar->dma_iova = iova;
			rcu_assign_pointer(bar->dma_page, page);
			pr_info(H2_NAME ": pinned one VFIO DMA page\n");
			ret = 0;
		} else if (ret >= 0) {
			ret = -EFAULT;
		}
	}
	mutex_unlock(&bar->control_lock);
	return ret;
}

static ssize_t h2_control_read(struct file *file, char __user *buf,
			       size_t count, loff_t *pos)
{
	struct h2_bar *bar = file->private_data;
	struct h2_register_write write;
	int ret;

	if (!bar->register_shadow || count != sizeof(write))
		return -EINVAL;
	ret = mutex_lock_interruptible(&bar->register_reader);
	if (ret)
		return ret;
	/* The controller applies each record before asking for the next one. */
	spin_lock(&bar->register_lock);
	if (bar->inflight_writeback) {
		bar->inflight_writeback->pending--;
		bar->inflight_writeback = NULL;
	}
	spin_unlock(&bar->register_lock);
	ret = wait_event_interruptible(bar->register_wait,
		!READ_ONCE(bar->register_ready) ||
		READ_ONCE(bar->register_failed) || !kfifo_is_empty(&bar->register_writes));
	if (ret)
		goto out;
	spin_lock(&bar->register_lock);
	if (bar->register_failed)
		ret = -EOVERFLOW;
	else if (!bar->register_ready) {
		spin_unlock(&bar->register_lock);
		goto out;
	} else if (!kfifo_peek(&bar->register_writes, &write))
		ret = -EAGAIN;
	spin_unlock(&bar->register_lock);
	if (ret)
		goto out;
	if (copy_to_user(buf, &write, sizeof(write))) {
		ret = -EFAULT;
		goto out;
	}
	spin_lock(&bar->register_lock);
	kfifo_skip(&bar->register_writes);
	if (write.width == sizeof(u32))
		bar->inflight_writeback = h2_writeback_for(bar, write.offset);
	spin_unlock(&bar->register_lock);
	ret = sizeof(write);
out:
	mutex_unlock(&bar->register_reader);
	return ret;
}

static int h2_control_mmap(struct file *file, struct vm_area_struct *vma)
{
	struct h2_bar *bar = file->private_data;

	if (bar->register_shadow && !vma->vm_pgoff &&
	    vma->vm_end - vma->vm_start == register_bytes) {
		if (!(vma->vm_flags & VM_SHARED) || (vma->vm_flags & VM_EXEC))
			return -EINVAL;
		vm_flags_clear(vma, VM_MAYEXEC);
		vm_flags_set(vma, VM_DONTCOPY | VM_DONTEXPAND | VM_DONTDUMP);
		return remap_vmalloc_range(vma, bar->register_shadow, 0);
	}
	if (vma->vm_pgoff > (mapped_doorbell ? 1 : 0) ||
	    vma->vm_end - vma->vm_start != PAGE_SIZE ||
	    !(vma->vm_flags & VM_SHARED) || (vma->vm_flags & VM_EXEC))
		return -EINVAL;

	vm_flags_clear(vma, VM_MAYEXEC);
	vm_flags_set(vma, VM_MIXEDMAP | VM_DONTCOPY | VM_DONTEXPAND | VM_DONTDUMP);
	vma->vm_private_data = file->private_data;
	vma->vm_ops = vma->vm_pgoff ? &h2_doorbell_vm_ops : &h2_dma_vm_ops;
	return 0;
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
	h2_register_stop(bar);
	h2_clear_irq_sources(bar);
	h2_revoke_dma(bar);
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
	.read = h2_control_read,
	.write = h2_control_write,
	.unlocked_ioctl = h2_control_ioctl,
	.mmap = h2_control_mmap,
	.release = h2_control_release,
};

static bool h2_msix_access(loff_t pos, size_t count)
{
	return pos >= H2_MSIX_OFFSET && pos < H2_MSIX_OFFSET + H2_MSIX_SIZE &&
		count <= H2_MSIX_OFFSET + H2_MSIX_SIZE - pos;
}

static bool h2_register_access(loff_t pos)
{
	return pos >= H2_REGISTER_OFFSET &&
		pos - H2_REGISTER_OFFSET < register_bytes;
}

static bool h2_register_valid(loff_t pos, size_t count)
{
	return (count == 1 || count == 2 || count == 4 || count == 8) &&
		IS_ALIGNED(pos, count) && count <= register_bytes - pos;
}

static ssize_t h2_register_write(struct h2_bar *bar, const char __user *buf,
				 size_t count, loff_t *pos)
{
	struct h2_register_write write = {};
	struct h2_writeback *writeback;
	__le64 value = 0;
	int ret;

	write.offset = *pos - H2_REGISTER_OFFSET;
	if (!h2_register_valid(write.offset, count))
		return -EINVAL;
	if (copy_from_user(&value, buf, count))
		return -EFAULT;
	write.width = count;
	write.value = le64_to_cpu(value);

	spin_lock(&bar->register_lock);
	if (!bar->register_ready)
		ret = -ENODEV;
	else if (bar->register_failed || !kfifo_put(&bar->register_writes, write)) {
		bar->register_failed = true;
		ret = -EOVERFLOW;
	} else {
		writeback = count == sizeof(u32) ? h2_writeback_for(bar, write.offset) : NULL;
		if (writeback) {
			writeback->value = ((u32)write.value & writeback->rule.preserve) |
				writeback->rule.fixed;
			writeback->pending++;
		}
		*pos += count;
		ret = count;
	}
	spin_unlock(&bar->register_lock);
	wake_up_interruptible(&bar->register_wait);
	return ret;
}

static ssize_t h2_read(struct vfio_device *vdev, char __user *buf,
		       size_t count, loff_t *pos)
{
	struct h2_bar *bar = to_h2_bar(vdev);
	ssize_t ret;

	if (h2_register_access(*pos)) {
		loff_t offset = *pos - H2_REGISTER_OFFSET;
		struct h2_writeback *writeback;
		__le32 posted;
		bool use_posted = false;

		if (!h2_register_valid(offset, count))
			return -EINVAL;
		if (!READ_ONCE(bar->register_ready) || READ_ONCE(bar->register_failed))
			return -ENODEV;
		if (count == sizeof(u32)) {
			spin_lock(&bar->register_lock);
			writeback = h2_writeback_for(bar, offset);
			if (writeback && writeback->pending) {
				posted = cpu_to_le32(writeback->value);
				use_posted = true;
			}
			spin_unlock(&bar->register_lock);
		}
		if (copy_to_user(buf, use_posted ? (void *)&posted :
				 bar->register_shadow + offset, count))
			return -EFAULT;
		*pos += count;
		return count;
	}
	if (*pos == H2_DOORBELL_OFFSET) {
		__le32 *reg = page_address(bar->pages[H2_DOORBELL_PAGE]);
		__le32 value = READ_ONCE(*reg);
		loff_t offset = 0;

		atomic64_inc(&bar->doorbell_reads);
		ret = simple_read_from_buffer(buf, count, &offset, &value, sizeof(value));
		if (ret > 0)
			*pos += ret;
		return ret;
	}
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

	if (h2_msix_access(*pos, count)) {
		if (clear_user(buf, count))
			return -EFAULT;
		*pos += count;
		return count;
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

	if (h2_register_access(*pos))
		return h2_register_write(bar, buf, count, pos);

	if (*pos == H2_DOORBELL_OFFSET) {
		__le32 *reg = page_address(bar->pages[H2_DOORBELL_PAGE]);
		__le32 value;

		if (count != sizeof(value))
			return -EINVAL;
		if (copy_from_user(&value, buf, sizeof(value)))
			return -EFAULT;
		WRITE_ONCE(*reg, value);
		atomic64_inc(&bar->doorbell_writes);
		*pos += sizeof(value);
		return sizeof(value);
	}
	if (h2_msix_access(*pos, count)) {
		/* QEMU owns the guest MSI-X table and pending bits. */
		*pos += count;
		return count;
	}
	if (*pos < 0 || *pos >= sizeof(data) || count > sizeof(data) - *pos)
		return -EINVAL;
	if (copy_from_user(data, buf, count))
		return -EFAULT;

	mutex_lock(&bar->config_lock);
	for (i = 0; i < count; i++) {
		offset = *pos + i;
		if ((offset >= PCI_COMMAND && offset < PCI_COMMAND + 2) ||
		    (offset >= PCI_BASE_ADDRESS_0 && offset < PCI_BASE_ADDRESS_1 + 4) ||
		    (offset >= PCI_BASE_ADDRESS_5 && offset < PCI_BASE_ADDRESS_5 + 4))
			bar->config[offset] = data[i];
	}
	put_unaligned_le16(get_unaligned_le16(bar->config + PCI_COMMAND) &
			   (PCI_COMMAND_MEMORY | PCI_COMMAND_INTX_DISABLE),
			   bar->config + PCI_COMMAND);
	addr = get_unaligned_le32(bar->config + PCI_BASE_ADDRESS_0);
	put_unaligned_le32(addr & ~(register_bytes ? register_bytes - 1 : PAGE_SIZE - 1),
			   bar->config + PCI_BASE_ADDRESS_0);
	addr = get_unaligned_le32(bar->config + PCI_BASE_ADDRESS_1);
	put_unaligned_le32(addr & PAGE_MASK, bar->config + PCI_BASE_ADDRESS_1);
	addr = get_unaligned_le32(bar->config + PCI_BASE_ADDRESS_5);
	put_unaligned_le32(addr & ~(H2_MSIX_SIZE - 1), bar->config + PCI_BASE_ADDRESS_5);
	mutex_unlock(&bar->config_lock);
	*pos += count;
	return count;
}

static void h2_clear_irqs(struct h2_bar *bar)
{
	unsigned int i;

	mutex_lock(&bar->irq_lock);
	for (i = 0; i < H2_MSIX_VECTORS; i++) {
		if (bar->irqs[i])
			eventfd_ctx_put(bar->irqs[i]);
		bar->irqs[i] = NULL;
	}
	mutex_unlock(&bar->irq_lock);
}

static void h2_vfio_close(struct vfio_device *vdev)
{
	struct h2_bar *bar = to_h2_bar(vdev);

	mutex_lock(&bar->control_lock);
	h2_register_stop(bar);
	h2_clear_irqs(bar);
	h2_clear_irq_sources(bar);
	mutex_unlock(&bar->control_lock);
}

static int h2_set_irqs(struct h2_bar *bar, void __user *user)
{
	struct eventfd_ctx *events[H2_MSIX_VECTORS] = {};
	struct vfio_irq_set request;
	s32 fds[H2_MSIX_VECTORS];
	size_t size;
	unsigned int i;
	int ret;

	if (copy_from_user(&request, user, sizeof(request)))
		return -EFAULT;
	if (request.index != VFIO_PCI_MSIX_IRQ_INDEX)
		return -EINVAL;
	ret = vfio_set_irqs_validate_and_prepare(&request, H2_MSIX_VECTORS,
						VFIO_PCI_NUM_IRQS, &size);
	if (ret)
		return ret;

	if (request.flags == (VFIO_IRQ_SET_DATA_NONE | VFIO_IRQ_SET_ACTION_TRIGGER) &&
	    !request.start && !request.count) {
		h2_clear_irqs(bar);
		return 0;
	}
	if (request.flags != (VFIO_IRQ_SET_DATA_EVENTFD | VFIO_IRQ_SET_ACTION_TRIGGER))
		return -EINVAL;
	if (copy_from_user(fds, user + sizeof(request), size))
		return -EFAULT;

	for (i = 0; i < request.count; i++) {
		if (fds[i] == -1)
			continue;
		events[i] = eventfd_ctx_fdget(fds[i]);
		if (IS_ERR(events[i])) {
			ret = PTR_ERR(events[i]);
			while (i)
				if (events[--i])
					eventfd_ctx_put(events[i]);
			return ret;
		}
	}

	mutex_lock(&bar->irq_lock);
	for (i = 0; i < request.count; i++) {
		struct eventfd_ctx *old = bar->irqs[request.start + i];

		bar->irqs[request.start + i] = events[i];
		if (old)
			eventfd_ctx_put(old);
	}
	mutex_unlock(&bar->irq_lock);
	return 0;
}

static long h2_ioctl(struct vfio_device *vdev, unsigned int cmd,
		     unsigned long arg)
{
	void __user *user = (void __user *)arg;

	switch (cmd) {
	case VFIO_DEVICE_IOEVENTFD:
		atomic64_inc(&to_h2_bar(vdev)->ioeventfd_requests);
		return -ENOTTY;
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
	case VFIO_DEVICE_SET_IRQS:
		return h2_set_irqs(to_h2_bar(vdev), user);
	case VFIO_DEVICE_GET_IRQ_INFO: {
		struct vfio_irq_info info;

		if (copy_from_user(&info, user, sizeof(info)))
			return -EFAULT;
		if (info.argsz < sizeof(info) || info.index >= VFIO_PCI_NUM_IRQS)
			return -EINVAL;
		info.flags = 0;
		info.count = 0;
		if (info.index == VFIO_PCI_MSIX_IRQ_INDEX) {
			info.flags = VFIO_IRQ_INFO_EVENTFD | VFIO_IRQ_INFO_NORESIZE;
			info.count = H2_MSIX_VECTORS;
		}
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
	} else if (info->index == VFIO_PCI_BAR0_REGION_INDEX) {
		info->flags = VFIO_REGION_INFO_FLAG_READ | VFIO_REGION_INFO_FLAG_WRITE;
		if (mapped_doorbell)
			info->flags |= VFIO_REGION_INFO_FLAG_MMAP;
		info->size = register_bytes ?: PAGE_SIZE;
		info->offset = register_bytes ? H2_REGISTER_OFFSET : H2_DOORBELL_OFFSET;
	} else if (info->index == VFIO_PCI_BAR1_REGION_INDEX) {
		info->flags = VFIO_REGION_INFO_FLAG_READ | VFIO_REGION_INFO_FLAG_MMAP;
		info->size = PAGE_SIZE;
		info->offset = H2_BAR_OFFSET;
	} else if (info->index == VFIO_PCI_BAR5_REGION_INDEX) {
		info->flags = VFIO_REGION_INFO_FLAG_READ | VFIO_REGION_INFO_FLAG_WRITE;
		info->size = H2_MSIX_SIZE;
		info->offset = H2_MSIX_OFFSET;
	}
	return 0;
}

static int h2_vfio_init(struct vfio_device *vdev)
{
	static const u8 values[H2_PAGES] = { 0, 0x5a, 0xa5, 0 };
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
	if (register_bytes) {
		bar->register_shadow = vmalloc_user(register_bytes);
		if (!bar->register_shadow)
			goto free_pages;
	}
	mutex_init(&bar->register_reader);
	spin_lock_init(&bar->register_lock);
	init_waitqueue_head(&bar->register_wait);
	INIT_KFIFO(bar->register_writes);
	RCU_INIT_POINTER(bar->bar_page, bar->pages[0]);
	mutex_init(&bar->control_lock);
	mutex_init(&bar->config_lock);
	mutex_init(&bar->irq_lock);
	put_unaligned_le16(PCI_VENDOR_ID_REDHAT, bar->config + PCI_VENDOR_ID);
	put_unaligned_le16(H2_DEVICE_ID, bar->config + PCI_DEVICE_ID);
	put_unaligned_le16(PCI_CLASS_OTHERS, bar->config + PCI_CLASS_DEVICE);
	put_unaligned_le16(PCI_STATUS_CAP_LIST, bar->config + PCI_STATUS);
	bar->config[PCI_CAPABILITY_LIST] = H2_MSIX_CAP;
	bar->config[H2_MSIX_CAP + PCI_CAP_LIST_ID] = PCI_CAP_ID_MSIX;
	put_unaligned_le16(H2_MSIX_VECTORS - 1, bar->config + H2_MSIX_CAP + PCI_MSIX_FLAGS);
	put_unaligned_le32(5, bar->config + H2_MSIX_CAP + PCI_MSIX_TABLE);
	put_unaligned_le32(PAGE_SIZE | 5, bar->config + H2_MSIX_CAP + PCI_MSIX_PBA);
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

	vfree(bar->register_shadow);
	cleanup_srcu_struct(&bar->bar_srcu);
	for (slot = 0; slot < H2_PAGES; slot++)
		__free_page(bar->pages[slot]);
}

static const struct vfio_device_ops h2_vfio_ops = {
	.init = h2_vfio_init,
	.release = h2_vfio_release,
	.close_device = h2_vfio_close,
	.ioctl = h2_ioctl,
	.read = h2_read,
	.write = h2_write,
	.mmap = h2_mmap,
	.get_region_info_caps = h2_region_info,
	.bind_iommufd = vfio_iommufd_emulated_bind,
	.unbind_iommufd = vfio_iommufd_emulated_unbind,
	.attach_ioas = vfio_iommufd_emulated_attach_ioas,
	.detach_ioas = vfio_iommufd_emulated_detach_ioas,
	.dma_unmap = h2_dma_unmap,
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

	snprintf(bar->control_name, sizeof(bar->control_name), "%s-%s",
		 H2_NAME, dev_name(&mdev->dev));
	bar->control = (struct miscdevice) {
		.minor = MISC_DYNAMIC_MINOR,
		.name = bar->control_name,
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
	h2_register_stop(bar);
	h2_clear_irq_sources(bar);
	h2_revoke_dma(bar);
	h2_select_page(bar, 0);
	bar->removed = true;
	mutex_unlock(&bar->control_lock);
	vfio_unregister_group_dev(&bar->vdev);
	pr_info(H2_NAME ": doorbells=%lld ioeventfd_requests=%lld\n",
		atomic64_read(&bar->doorbell_writes),
		atomic64_read(&bar->ioeventfd_requests));
	pr_info(H2_NAME ": doorbell_reads=%lld doorbell_faults=%lld\n",
		atomic64_read(&bar->doorbell_reads),
		atomic64_read(&bar->doorbell_faults));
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

	if (register_bytes && (register_bytes <= PAGE_SIZE ||
	    register_bytes > H2_REGISTER_OFFSET || !is_power_of_2(register_bytes) ||
	    mapped_doorbell))
		return -EINVAL;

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
