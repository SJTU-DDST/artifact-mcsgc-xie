"""Run the NoDPR worker ELF with simulated CDMA completions, without a board.

Usage: python3 sg_retry.py fixed.elf [--original original.elf]
Requires unicorn and pyelftools. The request and driver layouts below are
for cs_worker2, AArch64, Vitis 2023.1. Use an unstripped debug build.
"""

import argparse
from collections import Counter
from struct import pack

from elftools.elf.elffile import ELFFile
from unicorn import Uc, UC_ARCH_ARM64, UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_MODE_ARM
from unicorn.arm64_const import (
    UC_ARM64_REG_LR, UC_ARM64_REG_PC, UC_ARM64_REG_SP, UC_ARM64_REG_X0,
)

ARENA, REQUEST, EXIT = 0x61000000, 0x61080000, 0x610FF000
CR, SR = 0xA0030000, 0xA0030004
HW_HEAD, HW_COUNT, FIFO_HEAD, FIFO_TAIL = 88, 128, 160, 164  # Offsets in XAxiCdma.


class Worker:
    """Execute the firmware scheduler, SG polling, resets and actual spinlocks."""

    def __init__(self, path):
        """Map the worker image and initialize the firmware's own request queues."""
        self.cpu = cpu = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
        with open(path, "rb") as fp:
            elf = ELFFile(fp)
            self.sym = {s.name: s["st_value"] for s in elf.get_section_by_name(".symtab").iter_symbols()}
            for seg in elf.iter_segments():
                if seg["p_type"] == "PT_LOAD":
                    cpu.mem_map(seg["p_vaddr"], (seg["p_memsz"] + 4095) & ~4095)
                    cpu.mem_write(seg["p_vaddr"], seg.data())
        cpu.mem_map(ARENA, 0x100000)
        cpu.mem_map(0x7C400000, 0x600000)
        cpu.mem_map(CR, 0x10000)
        cpu.mem_write(SR, pack("<I", 0xA))  # Idle, scatter/gather supported.
        cpu.reg_write(UC_ARM64_REG_SP, EXIT - 16)
        self.calls = Counter()
        self.fault = self.fatal = self.stop = None
        self.attempts = []
        cpu.hook_add(UC_HOOK_MEM_READ, self.read_control, None, CR, CR)
        for name in ("linear_malloc", "signal_sgio_req_done", "Xil_In32", "xil_printf",
                     "__assert_func", "spinlock_acquire", "spinlock_release", "nsleep",
                     "XAxiCdma_Reset", "XAxiCdma_BdRingCntCalc", "XAxiCdma_BdRingCreate",
                     "XAxiCdma_BdRingClone", "XAxiCdma_BdRingAlloc", "XAxiCdma_BdRingToHw",
                     "XAxiCdma_BdRingFree", "XAxiCdma_BdRingFromHw"):
            pc = self.sym[name]
            cpu.hook_add(UC_HOOK_CODE, self.dispatch, name, pc, pc)
        self.call("cdma_init")
        assert cpu.reg_read(UC_ARM64_REG_X0) == 1
        self.lock = self.read(self.sym["cdma_lock"], 8)
        self.cdma = self.read(self.sym["cdma_inst"], 8)
        self.call("init_cs_io_reqs")
        self.calls.clear()

    def read_control(self, cpu, access, addr, size, value, data):
        """Model hardware reset completion and the idle status register."""
        if self.read(CR) & 4 and self.fatal != "timeout":
            cpu.mem_write(CR, pack("<II", 0, 0x1A if self.fatal == "sticky" else 0xA))

    def read(self, addr, size=4):
        """Read a little-endian scalar in firmware memory."""
        return int.from_bytes(self.cpu.mem_read(addr, size), "little")

    def call(self, name, *args):
        """Invoke an AAPCS64 routine, bounding even a stuck spin loop."""
        for i, arg in enumerate(args):
            self.cpu.reg_write(UC_ARM64_REG_X0 + i, arg)
        self.cpu.reg_write(UC_ARM64_REG_LR, EXIT)
        self.cpu.emu_start(self.sym[name], EXIT, count=25000000 if self.fatal == "timeout" else 500000)
        pc = self.cpu.reg_read(UC_ARM64_REG_PC)
        if not self.stop:
            assert pc == EXIT, (name, hex(pc))

    def dispatch(self, cpu, pc, size, name):
        """Inject faults at driver boundaries. Otherwise execute the linked driver."""
        self.calls[name] += 1
        a, b, c = (cpu.reg_read(UC_ARM64_REG_X0 + i) for i in range(3))
        result = None
        if name.startswith("spinlock_"):
            assert a == self.lock
            if name == "spinlock_release":
                assert self.read(a) == 1, "double unlock"
        elif name == "linear_malloc":
            result = ARENA
        elif name == "__assert_func" or (name == "xil_printf" and cpu.mem_read(a, 9) == b"Failed at"):
            self.stop = name
            cpu.emu_stop()
        elif name in ("signal_sgio_req_done", "xil_printf", "nsleep"):
            if name == "signal_sgio_req_done":
                assert a == REQUEST and not self.read(self.cdma + HW_COUNT)
                assert not self.read(self.lock)
            result = 0
        elif name == "XAxiCdma_Reset":
            assert self.read(self.lock)
            self.fault = None
        elif name == "XAxiCdma_BdRingCntCalc":
            result = 64  # A small ring keeps repeated reset tests inexpensive.
        elif name == "XAxiCdma_BdRingFromHw" and self.fault in ("sync", "sync_error"):
            self.complete(2, self.fault == "sync_error")
        elif name == self.fatal or name == self.fault:
            result = 1
        elif name == "XAxiCdma_BdRingToHw":
            assert self.read(self.lock) and not self.read(a + HW_COUNT)
            vector = []
            for _ in range(b):
                vector.append(bytes(cpu.mem_read(c + 8, 20)))
                c = self.read(c, 8)
            self.attempts.append(vector)
            if self.fault == "immediate":
                cpu.mem_write(SR, pack("<I", 0x1A))
        if result is not None:
            cpu.reg_write(UC_ARM64_REG_X0, result)
            cpu.reg_write(UC_ARM64_REG_PC, cpu.reg_read(UC_ARM64_REG_LR))

    def submit(self, count=3, fault=None):
        """Submit a migration of disjoint 4 KiB blocks via the production API."""
        self.fault = fault
        if fault == "engine":
            self.cpu.mem_write(SR, pack("<I", 0x1A))
        msg = pack("<4iQI4xQI4x", 1, 0, 2, 0, 0x800000, count * 4096, 0, count)
        msg += b"".join(pack("<QII", i * 8192, 0, 4096) for i in range(count))
        self.cpu.mem_write(REQUEST, msg)
        self.call("in_storage_migration", 0, 0x800000, count * 4096, REQUEST)

    def poll(self, batch, fault=None):
        """Return a batch of completed descriptors or inject an error."""
        self.fault = fault
        if fault == "engine":
            self.cpu.mem_write(SR, pack("<I", 0x1A))
        self.complete(batch, fault == "descriptor")
        self.call("schedule_cs_io_reqs")

    def complete(self, batch, error):
        """Set hardware completion bits on the requested prefix of the actual ring."""
        assert batch <= self.read(self.cdma + HW_COUNT)
        bd = self.read(self.cdma + HW_HEAD, 8)
        for _ in range(batch):
            status = 0x90000000 if error else 0x80000000
            self.cpu.mem_write(bd + 28, pack("<I", status))
            bd = self.read(bd, 8)

    def check(self, completed, resets):
        """Check balanced ownership, fresh retry state and exactly-once notification."""
        assert self.calls["signal_sgio_req_done"] == completed
        assert self.calls["XAxiCdma_Reset"] == resets
        assert self.calls["spinlock_acquire"] == self.calls["spinlock_release"] == completed + resets
        assert not self.read(self.lock)
        assert not self.read(self.sym["bd_done"]) and not self.read(self.sym["bd_submitted"])
        if not self.stop:
            assert not self.read(self.sym["current_cs_io_req"], 8)
            assert not self.read(self.sym["finished_vc_cnt"]) and not self.read(self.sym["sg_retry_cnt"])
            assert self.read(self.cdma + FIFO_HEAD) == self.read(self.cdma + FIFO_TAIL)


def normal(path, count):
    """Count the actual instructions for submission, an empty poll and completion."""
    worker = Worker(path)
    steps = 0

    def count_instruction(cpu, pc, size, data):
        """Count executed instructions, not simulated time or CPU cycles."""
        nonlocal steps
        steps += 1

    worker.cpu.hook_add(UC_HOOK_CODE, count_instruction)
    worker.submit(count)
    submitted = steps
    worker.poll(0)
    waiting = steps
    worker.poll(count)
    worker.check(1, 0)
    assert not worker.stop and worker.calls["XAxiCdma_BdRingToHw"] == 1
    assert worker.calls["Xil_In32"] == 4
    return (submitted, waiting - submitted, steps - waiting), worker.calls


def reproduce(path):
    """Detect the original self-lock using the PC and the missing release."""
    worker = Worker(path)
    worker.submit()
    worker.poll(1)
    try:
        worker.poll(0, "engine")
    except AssertionError:
        pc = worker.cpu.reg_read(UC_ARM64_REG_PC)
        assert pc - worker.sym["spinlock_acquire"] in (16, 20)
        assert worker.calls["spinlock_acquire"] == 2 and worker.read(worker.lock)
        assert worker.calls["spinlock_release"] == 0
        print(f"Original: self-lock at {pc:#x}, lock={worker.lock:#x}")
        return
    raise AssertionError("The original ELF did not reproduce the self-lock")


def test_retry(path):
    """Exercise partial completions, repeated errors and the next request."""
    for fault in ("engine", "descriptor", "XAxiCdma_BdRingFree"):
        worker = Worker(path)
        worker.submit()
        for _ in range(3):
            worker.poll(1)
            worker.poll(1, fault)
            assert not worker.read(worker.sym["finished_vc_cnt"])
            assert worker.read(worker.cdma + HW_COUNT) == 3
        assert len(worker.attempts) == 4 and worker.attempts.count(worker.attempts[0]) == 4
        worker.poll(2)
        assert not worker.calls["signal_sgio_req_done"]
        worker.poll(1)
        worker.check(1, 3)
        worker.submit(2)
        worker.poll(2)
        worker.check(2, 3)
        print("Recovered after partial completion:", fault)
    for fault in ("engine", "XAxiCdma_BdRingAlloc", "XAxiCdma_BdRingToHw", "immediate"):
        worker = Worker(path)
        worker.submit(fault=fault)
        worker.poll(3)
        worker.check(1, 1)
        print("Recovered during submission:", fault)


def test_sync(path):
    """Exercise the separate synchronous caller and check that it unlocks once."""
    for fault in ("sync", "sync_error"):
        worker = Worker(path)
        msg = pack("<I4xQ", 2, 8192)
        msg += b"".join(pack("<QQQ", 0x1000000000 + i, 0x1000800000 + i, 4096)
                        for i in (0, 4096))
        worker.cpu.mem_write(REQUEST, msg)
        worker.fault = fault
        worker.call("cdma_transfer_sg", REQUEST, 0, 0, 1, 1)
        assert not worker.stop and not worker.read(worker.lock)
        assert worker.calls["spinlock_acquire"] == worker.calls["spinlock_release"] == 1
        assert bool(worker.cpu.reg_read(UC_ARM64_REG_X0)) == (fault == "sync")
        assert worker.calls["XAxiCdma_Reset"] == (fault == "sync_error")
    print("Synchronous success and descriptor failure unlocked once")


def test_fatal(path):
    """The legacy CQ cannot represent failure, so never publish a false success."""
    worker = Worker(path)
    worker.submit()
    for _ in range(4):
        worker.poll(0, "engine")
    assert worker.stop == "xil_printf" and len(worker.attempts) == 4
    worker.check(0, 4)
    print("Retry limit enforced")
    for failure in ("XAxiCdma_BdRingCreate", "XAxiCdma_BdRingClone", "sticky", "timeout"):
        worker = Worker(path)
        worker.submit()
        worker.fatal = failure
        worker.poll(0, "engine")
        assert worker.stop == "xil_printf" and len(worker.attempts) == 1
        if failure == "timeout":
            assert worker.calls["nsleep"] == 1000000
            assert not worker.calls["XAxiCdma_BdRingCreate"]
        worker.check(0, 1)
        print("Stopped without a false completion:", failure)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixed")
    parser.add_argument("--original")
    args = parser.parse_args()
    if args.original:
        reproduce(args.original)
    for n in range(2, 33):
        current, calls = normal(args.fixed, n)
        if args.original:
            previous, original_calls = normal(args.original, n)
            assert calls == original_calls
            assert current[1:] == previous[1:] and current[0] <= previous[0]
            if n in (2, 3, 8, 16, 32):
                print(f"{n} BDs (submit, empty poll, complete): {previous} -> {current}")
    test_retry(args.fixed)
    test_sync(args.fixed)
    test_fatal(args.fixed)
    print("PASS")
