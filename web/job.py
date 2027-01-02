"""Start a browser in a Windows job object and report the memory of its tree.

python job.py MEMORY_MIB CPU_PERCENT_OF_ONE_CORE PROGRAM [ARGUMENT ...]

A limit of 0 means none. Each line on stdin is answered with one JSON line.
When stdin ends, every process that is left in the job is ended.
"""

import _winapi
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes

SIZE = ctypes.c_size_t
EXTENDED_LIMITS, PROCESS_LIST, CPU_RATE = 9, 3, 15
LIMIT_JOB_MEMORY, KILL_ON_JOB_CLOSE = 0x200, 0x2000
CPU_ENABLE, CPU_HARD_CAP = 0x1, 0x4
CREATE_SUSPENDED = 0x4
QUERY_LIMITED, VM_READ = 0x1000, 0x10


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64),
        ("job_time", ctypes.c_int64),
        ("flags", wintypes.DWORD),
        ("minimum_set", SIZE),
        ("maximum_set", SIZE),
        ("processes", wintypes.DWORD),
        ("affinity", SIZE),
        ("priority", wintypes.DWORD),
        ("scheduling", wintypes.DWORD),
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", BasicLimits),
        ("io", ctypes.c_uint64 * 6),
        ("process_memory", SIZE),
        ("job_memory", SIZE),
        ("peak_process_memory", SIZE),
        ("peak_job_memory", SIZE),
    ]


class CpuRate(ctypes.Structure):
    _fields_ = [("flags", wintypes.DWORD), ("rate", wintypes.DWORD)]


class ProcessList(ctypes.Structure):
    _fields_ = [("assigned", wintypes.DWORD), ("listed", wintypes.DWORD), ("ids", SIZE * 512)]


class Memory(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
        (name, SIZE)
        for name in (
            "peak_set",
            "set",
            "peak_paged",
            "paged",
            "peak_nonpaged",
            "nonpaged",
            "pagefile",
            "peak_pagefile",
            "private",
        )
    ]


kernel = ctypes.WinDLL("kernel32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)
HANDLE, BOOL, DWORD, POINTER = wintypes.HANDLE, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p
for library, name, result, arguments in (
    (kernel, "CreateJobObjectW", HANDLE, [POINTER, wintypes.LPCWSTR]),
    (kernel, "SetInformationJobObject", BOOL, [HANDLE, ctypes.c_int, POINTER, DWORD]),
    (kernel, "QueryInformationJobObject", BOOL, [HANDLE, ctypes.c_int, POINTER, DWORD, POINTER]),
    (kernel, "AssignProcessToJobObject", BOOL, [HANDLE, HANDLE]),
    (kernel, "TerminateJobObject", BOOL, [HANDLE, wintypes.UINT]),
    (kernel, "ResumeThread", DWORD, [HANDLE]),
    (kernel, "OpenProcess", HANDLE, [DWORD, BOOL, DWORD]),
    (kernel, "CloseHandle", BOOL, [HANDLE]),
    (psapi, "GetProcessMemoryInfo", BOOL, [HANDLE, POINTER, DWORD]),
):
    function = getattr(library, name)
    function.restype, function.argtypes = result, arguments


def checked(done):
    if not done:
        raise ctypes.WinError(ctypes.get_last_error())
    return done


def read(job, kind, structure):
    value = structure()
    checked(kernel.QueryInformationJobObject(job, kind, ctypes.byref(value), ctypes.sizeof(value), None))
    return value


def write(job, kind, value):
    checked(kernel.SetInformationJobObject(job, kind, ctypes.byref(value), ctypes.sizeof(value)))


class Job:
    def __init__(self, memory_mib, cpu_percent):
        self.handle = checked(kernel.CreateJobObjectW(None, None))
        limits = ExtendedLimits()
        limits.basic.flags = KILL_ON_JOB_CLOSE
        if memory_mib:
            limits.basic.flags |= LIMIT_JOB_MEMORY
            limits.job_memory = memory_mib << 20
        write(self.handle, EXTENDED_LIMITS, limits)
        if cpu_percent:
            # The rate counts all processors together, in hundredths of a percent.
            rate = max(1, round(cpu_percent * 100 / os.cpu_count()))
            write(self.handle, CPU_RATE, CpuRate(CPU_ENABLE | CPU_HARD_CAP, rate))
        self.working = self.private = 0
        self.peaks = {}
        self.lock = threading.Lock()

    def sample(self):
        with self.lock:
            ids = read(self.handle, PROCESS_LIST, ProcessList)
            working = private = 0
            for pid in ids.ids[: ids.listed]:
                process = kernel.OpenProcess(QUERY_LIMITED | VM_READ, False, pid)
                if not process:
                    continue
                memory = Memory()
                memory.size = ctypes.sizeof(memory)
                if psapi.GetProcessMemoryInfo(process, ctypes.byref(memory), memory.size):
                    working += memory.set
                    private += memory.private
                    self.peaks[pid] = memory.peak_set
                kernel.CloseHandle(process)
            self.working = max(self.working, working)
            self.private = max(self.private, private)
            return ids.listed

    def report(self):
        active = self.sample()
        limits = read(self.handle, EXTENDED_LIMITS, ExtendedLimits)
        rate = read(self.handle, CPU_RATE, CpuRate)
        return {
            "peakCommitBytes": limits.peak_job_memory,
            "peakWorkingSetSumBytes": self.working,
            "peakPrivateSumBytes": self.private,
            "processPeakWorkingSetBytes": self.peaks,
            "activeProcesses": active,
            "memoryLimitBytes": limits.job_memory if limits.basic.flags & LIMIT_JOB_MEMORY else 0,
            "cpuRate": rate.rate if rate.flags & CPU_ENABLE else 0,
        }


def main():
    job = Job(int(sys.argv[1]), float(sys.argv[2]))
    # Suspended until it is in the job, so that no child can start outside.
    process, thread, _, _ = _winapi.CreateProcess(
        None, subprocess.list2cmdline(sys.argv[3:]), None, None, False,
        CREATE_SUSPENDED, None, None, subprocess.STARTUPINFO(),
    )
    checked(kernel.AssignProcessToJobObject(job.handle, process))
    kernel.ResumeThread(thread)

    def watch():
        while True:
            job.sample()
            time.sleep(0.05)

    threading.Thread(target=watch, daemon=True).start()
    for _ in sys.stdin:
        print(json.dumps(job.report()), flush=True)
    end = time.monotonic() + 15
    while job.sample() and time.monotonic() < end:
        time.sleep(0.1)
    kernel.TerminateJobObject(job.handle, 0)


if __name__ == "__main__":
    main()
