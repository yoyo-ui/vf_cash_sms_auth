"""Static Windows 7 check (stdlib only): list the imports of every PE file that Windows 7 cannot provide.

Why static: Wine implements every modern Windows API, so it can never reproduce "The specified procedure could
not be found". Reading the import tables does, as long as DENY_* below is complete (it is a known-bad list, not
proof of compatibility: a clean scan lowers the risk, only a real Windows 7 PC removes it).

    python tools/win7_scan.py [--allow NAME ...] PATH [PATH ...]   # files, folders, or a PyInstaller one-file .exe
Exit code 1 when a file (not in --allow, matched by file name) statically imports something Windows 7 lacks.
"""
import os
import struct
import sys

# Functions added after Windows 7 SP1 (names are unique enough to match without the DLL).
DENY_FUNCS = {
    "GetSystemTimePreciseAsFileTime", "WaitOnAddress", "WakeByAddressSingle", "WakeByAddressAll",
    "SetThreadDescription", "GetThreadDescription", "ProcessPrng", "CreateFile2", "GetTempPath2W", "GetTempPath2A",
    "InitializeSynchronizationBarrier", "EnterSynchronizationBarrier", "DeleteSynchronizationBarrier",
    "GetCurrentPackageId", "GetCurrentPackageFullName", "VirtualAlloc2", "MapViewOfFile3", "VirtualAlloc2FromApp",
    "PathCchCanonicalizeEx", "PathCchAppendEx", "PathCchCombineEx", "PathCchSkipRoot", "PathCchRemoveFileSpec",
    "SetProcessMitigationPolicy", "GetProcessMitigationPolicy", "RtlGetDeviceFamilyInfoEnum", "CompareObjectHandles",
    "SetThreadInformation", "GetSystemCpuSetInformation", "SetFileInformationByName", "GetOsSafeBootMode",
    "WaitForMultipleObjectsEx2", "GetSystemTimeAdjustmentPrecise", "SetProcessDefaultCpuSets", "GetProcessDefaultCpuSets",
}
# DLLs / API-set contracts that do not exist on Windows 7.
DENY_DLLS = {
    "bcryptprimitives.dll", "api-ms-win-core-synch-l1-2-0.dll", "api-ms-win-core-synch-l1-2-1.dll",
    "api-ms-win-core-path-l1-1-0.dll", "api-ms-win-core-wow64-l1-1-1.dll", "api-ms-win-core-libraryloader-l1-2-0.dll",
    "api-ms-win-core-libraryloader-l1-2-1.dll", "api-ms-win-core-realtime-l1-1-1.dll", "api-ms-win-core-realtime-l1-1-2.dll",
}
PE_SUFFIXES = (".dll", ".pyd", ".exe")


def _sections(data, pe, nsec, opt_size):
    base = pe + 24 + opt_size
    out = []
    for i in range(nsec):
        vsize, va, rsize, raw = struct.unpack_from("<IIII", data, base + 40 * i + 8)
        out.append((va, max(vsize, rsize), raw))
    return out


def _rva(sections, rva):
    for va, size, raw in sections:
        if va <= rva < va + size:
            return raw + rva - va
    return None


def _cstr(data, off):
    end = data.index(b"\0", off)
    return data[off:end].decode("ascii", "replace")


def read_imports(path):
    """[(dll_lowercase, function_name_or_'#ordinal', 'static'|'delay')] from the import tables. [] if not a PE."""
    with open(path, "rb") as fh:
        data = fh.read()
    if data[:2] != b"MZ" or len(data) < 0x40:
        return []
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        return []
    nsec, = struct.unpack_from("<H", data, pe + 6)
    opt_size, = struct.unpack_from("<H", data, pe + 20)
    magic, = struct.unpack_from("<H", data, pe + 24)
    plus = magic == 0x20B
    dirs = pe + 24 + (112 if plus else 96)
    secs = _sections(data, pe, nsec, opt_size)
    step, flag = (8, 1 << 63) if plus else (4, 1 << 31)
    result = []

    def thunks(rva, dll, kind):
        off = _rva(secs, rva)
        while off is not None:
            value = int.from_bytes(data[off:off + step], "little")
            if value == 0:
                break
            if value & flag:
                result.append((dll, f"#{value & 0xFFFF}", kind))
            else:
                name_off = _rva(secs, value & 0x7FFFFFFF)
                if name_off is not None:
                    result.append((dll, _cstr(data, name_off + 2), kind))
            off += step

    imp_rva, imp_size = struct.unpack_from("<II", data, dirs + 8)
    off = _rva(secs, imp_rva) if imp_rva else None
    while off is not None:
        oft, _, _, name_rva, ft = struct.unpack_from("<IIIII", data, off)
        if not name_rva:
            break
        thunks(oft or ft, _cstr(data, _rva(secs, name_rva)).lower(), "static")
        off += 20
    if len(data) >= dirs + 13 * 8 + 8:                                     # delay-load table (Rust / MSVC use it)
        d_rva, _ = struct.unpack_from("<II", data, dirs + 13 * 8)
        off = _rva(secs, d_rva) if d_rva else None
        while off is not None:
            attrs, name_rva, _, _, int_rva = struct.unpack_from("<IIIII", data, off)
            if not name_rva:
                break
            thunks(int_rva, _cstr(data, _rva(secs, name_rva)).lower(), "delay")
            off += 32
    return result


def flag_imports(imports):
    """Messages for the imports Windows 7 cannot satisfy. Static ones stop the program from loading; delay-load ones
    (prefixed 'delay-load:') only fail when that function is actually called, often behind a fallback."""
    out = []
    for dll, func, kind in imports:
        what = f"{dll} (whole DLL missing on Windows 7)" if dll in DENY_DLLS else (f"{dll}!{func}" if func in DENY_FUNCS else "")
        if what:
            out.append(("delay-load: " if kind == "delay" else "") + what)
    return sorted(set(out))


def iter_pe_files(paths):
    for p in paths:
        if os.path.isdir(p):
            for root, _, files in os.walk(p):
                for f in files:
                    if f.lower().endswith(PE_SUFFIXES):
                        yield os.path.join(root, f)
        else:
            yield p


def extract_onefile(exe, dest):
    """Unpack the binaries of a PyInstaller one-file exe (needs PyInstaller, i.e. run it where the app was built)."""
    from PyInstaller.archive.readers import CArchiveReader
    reader = CArchiveReader(exe)
    count = 0
    for name in reader.toc:
        if name.lower().endswith(PE_SUFFIXES):
            target = os.path.join(dest, name.replace("\\", "/"))
            os.makedirs(os.path.dirname(target) or dest, exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(reader.extract(name))
            count += 1
    return count


def main(argv):
    import tempfile
    argv, allow = list(argv), set()
    while "--allow" in argv:
        i = argv.index("--allow")
        allow.add(argv[i + 1].lower())
        del argv[i:i + 2]
    paths, temp = [], None
    for a in argv:
        if a.lower().endswith(".exe") and os.path.isfile(a):
            try:
                temp = temp or tempfile.mkdtemp(prefix="win7scan_")
                print(f"{a}: unpacked {extract_onefile(a, temp)} binaries")
                paths.append(temp)
                continue
            except Exception as e:                                         # not a PyInstaller archive: scan it as a plain PE
                print(f"{a}: not unpacked ({e}); scanning it directly")
        paths.append(a)
    bad = 0
    for f in iter_pe_files(paths):
        try:
            hits = flag_imports(read_imports(f))
        except Exception as e:
            print(f"?? {f}: unreadable ({e})")
            continue
        if hits:
            hard = any(not h.startswith("delay-load: ") for h in hits)
            allowed = os.path.basename(f).lower() in allow
            bad += hard and not allowed
            print(f"{'FLAGGED' if hard and not allowed else 'note (allowed)' if allowed else 'note (delay-load only)'} {f}")
            for h in hits:
                print(f"    {h}")
    print(f"{'FAIL' if bad else 'OK'}: {bad} file(s) statically import something Windows 7 does not have")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
