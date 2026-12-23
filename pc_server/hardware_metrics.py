"""Disk and GPU load for the phone's PC page, read inside this process.

Windows' own counters (PDH) give the load and DXGI names the graphics cards. Until v1.9.8
this ran a new PowerShell every few seconds for as long as Lanyard was open.
"""

import ctypes
import re
import uuid
from ctypes import wintypes

UNKNOWN = {"disk_activity": -1.0, "gpus": [], "npu": -1.0}

_DISK_PATH = r"\PhysicalDisk(_Total)\% Disk Time"
_GPU_PATH = r"\GPU Engine(*)\Utilization Percentage"
_GPU_INSTANCE_RE = re.compile(r"luid_(0x[0-9a-f]+)_(0x[0-9a-f]+)_phys_\d+.*?engtype_(.+)$", re.IGNORECASE)

_PDH_FMT_DOUBLE = 0x00000200
_PDH_FMT_NOCAP100 = 0x00008000
_PDH_MORE_DATA = 0x800007D2
_PDH_CSTATUS_OK = (0, 1)  # valid data, new data
_DXGI_ADAPTER_FLAG_SOFTWARE = 2


class _CounterValue(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]


class _CounterItem(ctypes.Structure):
    _fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", _CounterValue)]


class _AdapterDesc1(ctypes.Structure):
    _fields_ = [
        ("Description", wintypes.WCHAR * 128),
        ("VendorId", wintypes.UINT), ("DeviceId", wintypes.UINT),
        ("SubSysId", wintypes.UINT), ("Revision", wintypes.UINT),
        ("DedicatedVideoMemory", ctypes.c_size_t), ("DedicatedSystemMemory", ctypes.c_size_t),
        ("SharedSystemMemory", ctypes.c_size_t),
        ("LuidLow", wintypes.DWORD), ("LuidHigh", wintypes.LONG),
        ("Flags", wintypes.UINT),
    ]


def _com_method(pointer, index, restype, *argtypes):
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(table[index])


def list_adapters():
    """The PC's graphics cards as [{"name", "luid"}], in the order Windows lists them."""
    dxgi = ctypes.WinDLL("dxgi")
    dxgi.CreateDXGIFactory1.restype = ctypes.c_long
    dxgi.CreateDXGIFactory1.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    iid = (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le)
    factory = ctypes.c_void_p()
    if dxgi.CreateDXGIFactory1(iid, ctypes.byref(factory)) < 0 or not factory:
        return []
    adapters, seen = [], set()
    try:
        enum_adapters1 = _com_method(factory, 12, ctypes.c_long, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p))
        for index in range(16):
            adapter = ctypes.c_void_p()
            if enum_adapters1(factory, index, ctypes.byref(adapter)) < 0 or not adapter:
                break
            try:
                desc = _AdapterDesc1()
                get_desc1 = _com_method(adapter, 10, ctypes.c_long, ctypes.POINTER(_AdapterDesc1))
                if get_desc1(adapter, ctypes.byref(desc)) < 0 or desc.Flags & _DXGI_ADAPTER_FLAG_SOFTWARE:
                    continue
                luid = (desc.LuidHigh & 0xFFFFFFFF, desc.LuidLow)
                if luid not in seen:
                    seen.add(luid)
                    adapters.append({"name": desc.Description.strip(), "luid": luid})
            finally:
                _com_method(adapter, 2, wintypes.ULONG)(adapter)
    finally:
        _com_method(factory, 2, wintypes.ULONG)(factory)
    return adapters


def summarize(disk_activity, gpu_samples, adapters):
    """Turns raw readings into the "disk_activity", "gpus" and "npu" fields the phone expects.

    gpu_samples is [(counter instance name, percent)]. Each instance is one program on one engine
    of one card, so a card's load is its busiest kind of engine, as in Task Manager.
    """
    engines = {}
    for instance, value in gpu_samples:
        match = _GPU_INSTANCE_RE.search(instance)
        if not match:
            continue
        luid = (int(match.group(1), 16), int(match.group(2), 16))
        engine = match.group(3).split("_")[0]
        by_engine = engines.setdefault(luid, {})
        by_engine[engine] = min(100.0, by_engine.get(engine, 0.0) + max(0.0, min(100.0, float(value))))

    gpus = []
    for index, adapter in enumerate(adapters):
        by_engine = engines.get(tuple(adapter["luid"]), {})
        peak = max(by_engine, key=by_engine.get) if by_engine else ""
        gpus.append({"index": index, "name": adapter["name"] or f"GPU {index}",
                     "utilization": round(by_engine[peak], 1) if peak else -1.0, "engine": peak})
    known = disk_activity is not None and disk_activity >= 0
    return {
        "disk_activity": round(min(100.0, float(disk_activity)), 1) if known else -1.0,
        "gpus": gpus,
        # Windows keeps NPU load in separate counters. Don't guess it from a GPU or adapter name.
        "npu": -1.0,
    }


class HardwareMetrics:
    """An open set of Windows counters. Rates need two readings, so the first read() is unknown."""

    def __init__(self):
        self._pdh = pdh = ctypes.WinDLL("pdh")
        handle_out = ctypes.POINTER(wintypes.HANDLE)
        pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, handle_out]
        pdh.PdhAddEnglishCounterW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_size_t, handle_out]
        pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
        pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
        pdh.PdhGetFormattedCounterValue.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
                                                    ctypes.POINTER(_CounterValue)]
        pdh.PdhGetFormattedCounterArrayW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                     ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                                                     ctypes.c_void_p]
        for name in ("PdhOpenQueryW", "PdhAddEnglishCounterW", "PdhCollectQueryData", "PdhCloseQuery",
                     "PdhGetFormattedCounterValue", "PdhGetFormattedCounterArrayW"):
            getattr(pdh, name).restype = wintypes.DWORD
        self._query = wintypes.HANDLE()
        status = pdh.PdhOpenQueryW(None, 0, ctypes.byref(self._query))
        if status:
            raise OSError(f"PdhOpenQuery failed: 0x{status:08X}")
        self._disk = self._add(_DISK_PATH)
        self._gpu = self._add(_GPU_PATH)
        self._readings = 0
        try:
            self._adapters = list_adapters()
        except OSError:
            self._adapters = []

    def _add(self, path):
        counter = wintypes.HANDLE()
        return None if self._pdh.PdhAddEnglishCounterW(self._query, path, 0, ctypes.byref(counter)) else counter

    def read(self):
        """The load since the previous read(), or None when there is nothing to compare with yet."""
        if self._pdh.PdhCollectQueryData(self._query):
            return None
        self._readings += 1
        if self._readings < 2:
            return None
        return summarize(self._disk_value(), self._gpu_values(), self._adapters)

    def _disk_value(self):
        value = _CounterValue()
        if self._disk is None or self._pdh.PdhGetFormattedCounterValue(
                self._disk, _PDH_FMT_DOUBLE, None, ctypes.byref(value)):
            return None
        return max(0.0, value.doubleValue) if value.CStatus in _PDH_CSTATUS_OK else None

    def _gpu_values(self):
        if self._gpu is None:
            return []
        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        flags = _PDH_FMT_DOUBLE | _PDH_FMT_NOCAP100
        status = self._pdh.PdhGetFormattedCounterArrayW(self._gpu, flags, ctypes.byref(size), ctypes.byref(count), None)
        if status != _PDH_MORE_DATA or not size.value:
            return []
        buffer = ctypes.create_string_buffer(size.value)
        if self._pdh.PdhGetFormattedCounterArrayW(self._gpu, flags, ctypes.byref(size), ctypes.byref(count), buffer):
            return []
        items = ctypes.cast(buffer, ctypes.POINTER(_CounterItem))
        return [(items[i].szName, items[i].FmtValue.doubleValue) for i in range(count.value)
                if items[i].FmtValue.CStatus in _PDH_CSTATUS_OK]

    def close(self):
        if self._query:
            self._pdh.PdhCloseQuery(self._query)
            self._query = wintypes.HANDLE()
