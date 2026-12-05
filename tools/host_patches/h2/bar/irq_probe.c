// SPDX-License-Identifier: GPL-2.0-only
// ABOUTME: Count synthetic H2 MSI-X interrupts inside the test guest.
// ABOUTME: Test both vector routing and removal of the guest IRQ registration.

#include <linux/interrupt.h>
#include <linux/module.h>
#include <linux/pci.h>

static struct pci_dev *device;
static const char *const names[] = { "h2-vector-0", "h2-vector-1" };

static irqreturn_t h2_irq(int irq, void *data)
{
	return IRQ_HANDLED;
}

static int __init h2_irq_init(void)
{
	int allocated, ret;
	unsigned int i;

	device = pci_get_device(PCI_VENDOR_ID_REDHAT, 0xf2a0, NULL);
	if (!device)
		return -ENODEV;
	ret = pci_enable_device(device);
	if (ret)
		goto put;
	allocated = pci_alloc_irq_vectors(device, ARRAY_SIZE(names),
					  ARRAY_SIZE(names), PCI_IRQ_MSIX);
	if (allocated < 0) {
		ret = allocated;
		goto disable;
	}
	for (i = 0; i < ARRAY_SIZE(names); i++) {
		ret = request_irq(pci_irq_vector(device, i), h2_irq, 0, names[i], device);
		if (ret)
			goto free;
	}
	return 0;

free:
	while (i)
		free_irq(pci_irq_vector(device, --i), device);
	pci_free_irq_vectors(device);
disable:
	pci_disable_device(device);
put:
	pci_dev_put(device);
	return ret;
}

static void __exit h2_irq_exit(void)
{
	unsigned int i;

	for (i = 0; i < ARRAY_SIZE(names); i++)
		free_irq(pci_irq_vector(device, i), device);
	pci_free_irq_vectors(device);
	pci_disable_device(device);
	pci_dev_put(device);
}

module_init(h2_irq_init);
module_exit(h2_irq_exit);
MODULE_LICENSE("GPL");
