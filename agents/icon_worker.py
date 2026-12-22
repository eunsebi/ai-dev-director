"""One-shot Linux Builder process. Only the empty staging tree is accessible."""
import ctypes as c
import os
from pathlib import Path
import resource
import struct
import sys
import zlib


def isolate():
    libc = c.CDLL(None, use_errno=True)
    abi = libc.syscall(444, 0, 0, 1)
    if abi < 3 or libc.prctl(38, 1, 0, 0, 0):
        raise RuntimeError("Landlock v3 required")
    mask = (1 << (16 if abi >= 5 else 15)) - 1
    rules = libc.syscall(444, c.byref(c.c_uint64(mask)), 8, 0)
    directory = os.open(".", os.O_PATH)
    # Read files, enumerate directories, only write and truncate.
    rule = struct.pack("=Qi", sum(1 << i for i in (1, 2, 3, 14)), directory)
    if rules < 0 or libc.syscall(445, rules, 1, rule, 0) or libc.syscall(446, rules, 0):
        raise RuntimeError("Landlock failed")
    os.close(directory)
    os.close(rules)


def restrict_calls(lib):
    lib.seccomp_init.restype = c.c_void_p
    ctx = c.c_void_p(lib.seccomp_init(0x50001))
    if not ctx:
        raise RuntimeError("seccomp unavailable")
    for name in ("read write close fstat newfstatat statx lseek brk mmap munmap mremap "
                 "mprotect madvise openat mkdir mkdirat getcwd readlink readlinkat "
                 "getdents64 fcntl ioctl exit exit_group rt_sigreturn clock_gettime").split():
        nr = lib.seccomp_syscall_resolve_name(name.encode())
        if nr >= 0 and lib.seccomp_rule_add(ctx, 0x7fff0000, nr, 0):
            raise RuntimeError("seccomp rule failed")
    if lib.seccomp_load(ctx):
        raise RuntimeError("seccomp failed")


if __name__ == "__main__":
    source = sys.stdin.buffer.read(131072)
    resource.setrlimit(resource.RLIMIT_CPU, (4, 4))
    resource.setrlimit(resource.RLIMIT_AS, (128 << 20, 128 << 20))
    resource.setrlimit(resource.RLIMIT_FSIZE, (5 << 20, 5 << 20))
    lib = c.CDLL("libseccomp.so.2")
    isolate()
    restrict_calls(lib)
    script = str(Path.cwd() / "scripts/make_icon.py")
    exec(compile(source, script, "exec"), {"__file__": script, "__name__": "__main__"})
