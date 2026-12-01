"""The Windows calls the tools make through ctypes: job objects (lock.py and test runners), Authenticode signatures
and elevated runs (setup.py), and other processes' command lines (pipeline.py). These avoid Windows PowerShell,
which fails to load its own modules when started from PowerShell 7 (inheriting pwsh's PSModulePath)."""

import ctypes
import ctypes.wintypes as wt

kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

PROCESS_ALL_ACCESS = 0x1F0FFF
HIGH_PRIORITY_CLASS = 0x80  # SetPriorityClass, and a creation flag
CREATE_SUSPENDED = 0x4
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9  # JOBOBJECTINFOCLASS


class JobLimits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, its BASIC_LIMIT_INFORMATION inline
    _fields_ = [
        ('PerProcessUserTimeLimit', ctypes.c_int64),
        ('PerJobUserTimeLimit', ctypes.c_int64),
        ('LimitFlags', wt.DWORD),
        ('MinimumWorkingSetSize', ctypes.c_size_t),
        ('MaximumWorkingSetSize', ctypes.c_size_t),
        ('ActiveProcessLimit', wt.DWORD),
        ('Affinity', ctypes.c_size_t),
        ('PriorityClass', wt.DWORD),
        ('SchedulingClass', wt.DWORD),
        ('IoCounters', ctypes.c_uint64 * 6),
        ('ProcessMemoryLimit', ctypes.c_size_t),
        ('JobMemoryLimit', ctypes.c_size_t),
        ('PeakProcessMemoryUsed', ctypes.c_size_t),
        ('PeakJobMemoryUsed', ctypes.c_size_t),
    ]


kernel32.GetCurrentProcess.restype = wt.HANDLE
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
kernel32.SetProcessAffinityMask.argtypes = [wt.HANDLE, ctypes.c_size_t]
kernel32.SetPriorityClass.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CreateJobObjectW.restype = wt.HANDLE
kernel32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
kernel32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
kernel32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]


def check(ok, what):
    """ok, or an OSError with Windows' last error when it is 0 or None."""
    if not ok:
        raise OSError(ctypes.get_last_error(), f'{what} failed')
    return ok


def kill_on_close_job():
    """A new job object that ends its processes when its last handle closes."""
    job = check(kernel32.CreateJobObjectW(None, None), 'CreateJobObject')
    limits = JobLimits(LimitFlags=JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
    size = ctypes.sizeof(limits)
    check(
        kernel32.SetInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), size),
        'SetInformationJobObject',
    )
    return job


# ---------------------------------------------------------------- Authenticode

wintrust = ctypes.WinDLL('wintrust', use_last_error=True)
crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)


class Guid(ctypes.Structure):
    _fields_ = [('Data1', wt.DWORD), ('Data2', wt.WORD), ('Data3', wt.WORD), ('Data4', wt.BYTE * 8)]


# WINTRUST_ACTION_GENERIC_VERIFY_V2, Authenticode's policy
GENERIC_VERIFY_V2 = Guid(0x00AAC56B, 0xCD44, 0x11D0, (wt.BYTE * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE))


class WintrustFileInfo(ctypes.Structure):  # WINTRUST_FILE_INFO
    _fields_ = [
        ('cbStruct', wt.DWORD),
        ('pcwszFilePath', wt.LPCWSTR),
        ('hFile', wt.HANDLE),
        ('pgKnownSubject', ctypes.c_void_p),
    ]


class WintrustData(ctypes.Structure):  # WINTRUST_DATA, its union as the file pointer
    _fields_ = [
        ('cbStruct', wt.DWORD),
        ('pPolicyCallbackData', ctypes.c_void_p),
        ('pSIPClientData', ctypes.c_void_p),
        ('dwUIChoice', wt.DWORD),
        ('fdwRevocationChecks', wt.DWORD),
        ('dwUnionChoice', wt.DWORD),
        ('pFile', ctypes.POINTER(WintrustFileInfo)),
        ('dwStateAction', wt.DWORD),
        ('hWVTStateData', wt.HANDLE),
        ('pwszURLReference', wt.LPWSTR),
        ('dwProvFlags', wt.DWORD),
        ('dwUIContext', wt.DWORD),
        ('pSignatureSettings', ctypes.c_void_p),
    ]


class CryptProviderCert(ctypes.Structure):  # CRYPT_PROVIDER_CERT, its first two fields
    _fields_ = [('cbStruct', wt.DWORD), ('pCert', ctypes.c_void_p)]


class CryptProviderSigner(ctypes.Structure):  # CRYPT_PROVIDER_SGNR, up to its chain
    _fields_ = [
        ('cbStruct', wt.DWORD),
        ('sftVerifyAsOf', wt.DWORD * 2),  # FILETIME
        ('csCertChain', wt.DWORD),
        ('pasCertChain', ctypes.c_void_p),
        ('dwSignerType', wt.DWORD),
        ('psSigner', ctypes.c_void_p),
        ('dwError', wt.DWORD),
        ('csCounterSigners', wt.DWORD),
        ('pasCounterSigners', ctypes.c_void_p),
        ('pChainContext', ctypes.c_void_p),
    ]


class CertChainContext(ctypes.Structure):  # CERT_CHAIN_CONTEXT, up to its TrustStatus
    _fields_ = [('cbSize', wt.DWORD), ('dwErrorStatus', wt.DWORD), ('dwInfoStatus', wt.DWORD)]


WTD_UI_NONE = 2
WTD_REVOKE_NONE = 0
WTD_REVOKE_WHOLECHAIN = 1
WTD_REVOCATION_CHECK_CHAIN_EXCLUDE_ROOT = 0x80
# The chain's TrustStatus bits that say revocation wasn't actually checked: WinVerifyTrust's policy can still
# return success with them (a proxy blocking the revocation servers, nothing cached).
CERT_TRUST_REVOCATION_STATUS_UNKNOWN = 0x40
CERT_TRUST_IS_OFFLINE_REVOCATION = 0x01000000
WTD_CHOICE_FILE = 1
WTD_STATEACTION_VERIFY = 1
WTD_STATEACTION_CLOSE = 2
WTD_REVOCATION_CHECK_NONE = 0x10
CERT_NAME_RDN_TYPE = 2
CERT_NAME_ATTR_TYPE = 3
OID_ORGANIZATION = b'2.5.4.10'  # szOID_ORGANIZATION_NAME
CERT_X500_NAME_STR = 3
CERT_NAME_STR_REVERSE_FLAG = 0x02000000
# WinVerifyTrust's results, named as Get-AuthenticodeSignature's SignatureStatus names them
TRUST_STATUS = {
    0: 'Valid',
    0x800B0100: 'NotSigned',  # TRUST_E_NOSIGNATURE
    0x800B0003: 'NotSupportedFileFormat',  # TRUST_E_SUBJECT_FORM_UNKNOWN
    0x80096010: 'HashMismatch',  # TRUST_E_BAD_DIGEST
    0x800B0109: 'NotTrusted',  # CERT_E_UNTRUSTEDROOT
    0x800B010A: 'NotTrusted',  # CERT_E_CHAINING
    0x800B0111: 'NotTrusted',  # TRUST_E_EXPLICIT_DISTRUST
    0x800B0101: 'NotTrusted',  # CERT_E_EXPIRED
    0x800B010C: 'NotTrusted',  # CERT_E_REVOKED
    0x800B010E: 'UnknownError',  # CERT_E_REVOCATION_FAILURE: revocation couldn't be checked (offline)
}

wintrust.WinVerifyTrust.restype = wt.LONG
wintrust.WinVerifyTrust.argtypes = [wt.HWND, ctypes.POINTER(Guid), ctypes.c_void_p]
wintrust.WTHelperProvDataFromStateData.restype = ctypes.c_void_p
wintrust.WTHelperProvDataFromStateData.argtypes = [wt.HANDLE]
wintrust.WTHelperGetProvSignerFromChain.restype = ctypes.POINTER(CryptProviderSigner)
wintrust.WTHelperGetProvSignerFromChain.argtypes = [ctypes.c_void_p, wt.DWORD, wt.BOOL, wt.DWORD]
wintrust.WTHelperGetProvCertFromChain.restype = ctypes.POINTER(CryptProviderCert)
wintrust.WTHelperGetProvCertFromChain.argtypes = [ctypes.POINTER(CryptProviderSigner), wt.DWORD]
crypt32.CertGetNameStringW.restype = wt.DWORD
crypt32.CertGetNameStringW.argtypes = [ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.LPWSTR, wt.DWORD]


def authenticode(path, revocation=False):
    """(status, signer subject, signer organization) of a file's embedded Authenticode signature: status as
    Get-AuthenticodeSignature names it ('Valid', 'NotSigned', 'HashMismatch', 'NotTrusted', ...), the signing
    certificate's subject 'CN=..., O=..., C=...' (for messages) and its Organization attribute, read by OID (for
    the checks: a subject's text can carry 'O=...' inside another attribute's quoted value); '' when there is
    none. revocation: also check that no certificate in the chain was revoked (needs the network; a check that
    can't be made is 'UnknownError'), for a download whose hash isn't pinned. Without it, revocation isn't
    checked: the pinned hash vouches for the file."""
    info = WintrustFileInfo(cbStruct=ctypes.sizeof(WintrustFileInfo), pcwszFilePath=str(path))
    data = WintrustData(
        cbStruct=ctypes.sizeof(WintrustData),
        dwUIChoice=WTD_UI_NONE,
        fdwRevocationChecks=WTD_REVOKE_WHOLECHAIN if revocation else WTD_REVOKE_NONE,
        dwUnionChoice=WTD_CHOICE_FILE,
        pFile=ctypes.pointer(info),
        dwStateAction=WTD_STATEACTION_VERIFY,
        dwProvFlags=WTD_REVOCATION_CHECK_CHAIN_EXCLUDE_ROOT if revocation else WTD_REVOCATION_CHECK_NONE,
    )
    action = Guid.from_buffer_copy(GENERIC_VERIFY_V2)
    try:
        result = wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(data)) & 0xFFFFFFFF
        cert = signer_cert(data.hWVTStateData)
        if revocation and result == 0 and not revocation_checked(data.hWVTStateData):
            result = 0x800B010E  # CERT_E_REVOCATION_FAILURE
        kind = wt.DWORD(CERT_X500_NAME_STR | CERT_NAME_STR_REVERSE_FLAG)
        return (
            TRUST_STATUS.get(result, f'error 0x{result:08X}'),
            cert_name(cert, CERT_NAME_RDN_TYPE, ctypes.cast(ctypes.byref(kind), ctypes.c_void_p)),
            cert_name(cert, CERT_NAME_ATTR_TYPE, ctypes.cast(ctypes.c_char_p(OID_ORGANIZATION), ctypes.c_void_p)),
        )
    finally:
        data.dwStateAction = WTD_STATEACTION_CLOSE
        wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(data))


def signer(state):
    """WinVerifyTrust's first signer (a CRYPT_PROVIDER_SGNR pointer), or None."""
    provider = wintrust.WTHelperProvDataFromStateData(state) if state else None
    found = wintrust.WTHelperGetProvSignerFromChain(provider, 0, False, 0) if provider else None
    return found or None


def signer_cert(state):
    """The signing certificate (a PCCERT_CONTEXT) WinVerifyTrust found, or None."""
    found = signer(state)
    cert = wintrust.WTHelperGetProvCertFromChain(found, 0) if found else None
    return cert.contents.pCert if cert and cert.contents.pCert else None


def revocation_checked(state):
    """Whether the signer's chain says revocation was checked: not offline, not unknown."""
    found = signer(state)
    chain = found.contents.pChainContext if found else None
    if not chain:
        return False
    status = ctypes.cast(chain, ctypes.POINTER(CertChainContext)).contents.dwErrorStatus
    return not status & (CERT_TRUST_REVOCATION_STATUS_UNKNOWN | CERT_TRUST_IS_OFFLINE_REVOCATION)


def cert_name(cert, kind, parameter):
    """CertGetNameStringW of the certificate's subject (parameter: its pvTypePara), or '' (no certificate, or
    no such attribute)."""
    if not cert:
        return ''
    size = crypt32.CertGetNameStringW(cert, kind, 0, parameter, None, 0)
    buffer = ctypes.create_unicode_buffer(size)
    crypt32.CertGetNameStringW(cert, kind, 0, parameter, buffer, size)
    return buffer.value


# ---------------------------------------------------------------- elevated runs

shell32 = ctypes.WinDLL('shell32', use_last_error=True)


class ShellExecuteInfo(ctypes.Structure):  # SHELLEXECUTEINFOW
    _fields_ = [
        ('cbSize', wt.DWORD),
        ('fMask', wt.ULONG),
        ('hwnd', wt.HWND),
        ('lpVerb', wt.LPCWSTR),
        ('lpFile', wt.LPCWSTR),
        ('lpParameters', wt.LPCWSTR),
        ('lpDirectory', wt.LPCWSTR),
        ('nShow', ctypes.c_int),
        ('hInstApp', wt.HINSTANCE),
        ('lpIDList', ctypes.c_void_p),
        ('lpClass', wt.LPCWSTR),
        ('hkeyClass', wt.HKEY),
        ('dwHotKey', wt.DWORD),
        ('hIconOrMonitor', wt.HANDLE),
        ('hProcess', wt.HANDLE),
    ]


SEE_MASK_NOCLOSEPROCESS = 0x40
SEE_MASK_NOASYNC = 0x100
# No error dialogs (a missing program): ShellExecuteEx fails with the error instead, and ERROR_CANCELLED
# then only means a refused UAC prompt, which this flag does not hide.
SEE_MASK_FLAG_NO_UI = 0x400
SW_SHOWNORMAL = 1
INFINITE = 0xFFFFFFFF
ERROR_CANCELLED = 1223  # the user said no to UAC

shell32.ShellExecuteExW.restype = wt.BOOL
shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(ShellExecuteInfo)]
WAIT_OBJECT_0 = 0
STILL_ACTIVE = 259
kernel32.GetSystemDirectoryW.restype = wt.UINT
kernel32.GetSystemDirectoryW.argtypes = [wt.LPWSTR, wt.UINT]
kernel32.WaitForSingleObject.restype = wt.DWORD
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]


def system_program(name):
    """The full path of a program in System32 (dism.exe, msiexec.exe): ShellExecuteEx looks for a bare name in
    the current folder first, and an elevated run mustn't pick up a file of that name there."""
    buffer = ctypes.create_unicode_buffer(260)
    size = check(kernel32.GetSystemDirectoryW(buffer, len(buffer)), 'GetSystemDirectory')
    if size >= len(buffer):
        buffer = ctypes.create_unicode_buffer(size)
        check(kernel32.GetSystemDirectoryW(buffer, size), 'GetSystemDirectory')
    return buffer.value + '\\' + name


def run_elevated(program, arguments):
    """Run a program (a full path) with administrator rights (UAC asks), wait for it and return its exit
    code. Raises an OSError with errno ERROR_CANCELLED when the user refuses, and a RuntimeError when the run
    can't be waited for."""
    info = ShellExecuteInfo(
        cbSize=ctypes.sizeof(ShellExecuteInfo),
        fMask=SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC | SEE_MASK_FLAG_NO_UI,
        lpVerb='runas',
        lpFile=str(program),
        lpParameters=arguments,
        nShow=SW_SHOWNORMAL,
    )
    check(shell32.ShellExecuteExW(ctypes.byref(info)), f'Running {program} as administrator')
    if not info.hProcess:  # handed to a process that was already running: nothing to wait for
        raise RuntimeError(f'{program} started without a process to wait for, so its result is unknown')
    try:
        if kernel32.WaitForSingleObject(info.hProcess, INFINITE) != WAIT_OBJECT_0:
            raise OSError(ctypes.get_last_error(), f'Waiting for {program} failed')
        code = wt.DWORD()
        check(kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code)), 'GetExitCodeProcess')
        if code.value == STILL_ACTIVE:
            raise RuntimeError(f'{program} is still running after the wait')
        return code.value
    finally:
        kernel32.CloseHandle(info.hProcess)


# ---------------------------------------------------------------- other processes' command lines

ntdll = ctypes.WinDLL('ntdll')


class ProcessEntry(ctypes.Structure):  # PROCESSENTRY32W
    _fields_ = [
        ('dwSize', wt.DWORD),
        ('cntUsage', wt.DWORD),
        ('th32ProcessID', wt.DWORD),
        ('th32DefaultHeapID', ctypes.c_size_t),
        ('th32ModuleID', wt.DWORD),
        ('cntThreads', wt.DWORD),
        ('th32ParentProcessID', wt.DWORD),
        ('pcPriClassBase', wt.LONG),
        ('dwFlags', wt.DWORD),
        ('szExeFile', wt.WCHAR * 260),
    ]


class UnicodeString(ctypes.Structure):  # UNICODE_STRING
    _fields_ = [('Length', wt.USHORT), ('MaximumLength', wt.USHORT), ('Buffer', ctypes.c_void_p)]


TH32CS_SNAPPROCESS = 0x2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_COMMAND_LINE_INFORMATION = 60  # PROCESSINFOCLASS ProcessCommandLineInformation, Windows 8.1 and later
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(ProcessEntry)]
kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(ProcessEntry)]
ntdll.NtQueryInformationProcess.restype = wt.LONG
ntdll.NtQueryInformationProcess.argtypes = [
    wt.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wt.ULONG,
    ctypes.POINTER(wt.ULONG),
]


def process_ids(name):
    """The ids of the running processes whose executable is called name ('Unity.exe')."""
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot in (None, INVALID_HANDLE_VALUE):
        raise OSError(ctypes.get_last_error(), 'CreateToolhelp32Snapshot failed')
    try:
        entry = ProcessEntry(dwSize=ctypes.sizeof(ProcessEntry))
        found = []
        more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            if entry.szExeFile.lower() == name.lower():
                found.append(entry.th32ProcessID)
            more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        return found
    finally:
        kernel32.CloseHandle(snapshot)


def command_line(pid):
    """A process's command line, or None when it is gone or not this user's to read."""
    process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return None
    try:
        needed = wt.ULONG()
        ntdll.NtQueryInformationProcess(process, PROCESS_COMMAND_LINE_INFORMATION, None, 0, ctypes.byref(needed))
        if not needed.value:
            return None
        buffer = ctypes.create_string_buffer(needed.value)
        status = ntdll.NtQueryInformationProcess(
            process, PROCESS_COMMAND_LINE_INFORMATION, buffer, needed, ctypes.byref(needed)
        )
        if status < 0:
            return None
        text = UnicodeString.from_buffer(buffer)
        return ctypes.wstring_at(text.Buffer, text.Length // 2) if text.Buffer else ''
    finally:
        kernel32.CloseHandle(process)


def command_lines(name):
    """The command lines of the running processes called name that this user can read."""
    return [line for line in map(command_line, process_ids(name)) if line is not None]
