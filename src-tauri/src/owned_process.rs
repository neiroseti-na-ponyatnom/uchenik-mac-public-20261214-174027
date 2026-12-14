//! Дескрипторы только собственного sidecar: не искать и не останавливать процесс по порту.
//! Tauri 2.6.0 сообщает Terminated после опустошения stdout/stderr; это может запаздывать.
//! Здесь используются документированные Win32 OpenProcess/WaitForSingleObject/Toolhelp32.
use std::ffi::c_void;
use std::io;
use std::path::Path;
use std::sync::OnceLock;
use std::net::{SocketAddr, TcpStream};

#[repr(C)]
#[derive(Clone, Copy)]
struct TcpOwnerRow {
    state: u32,
    local_addr: u32,
    local_port: u32,
    remote_addr: u32,
    remote_port: u32,
    owner_pid: u32,
}

#[link(name = "iphlpapi")]
extern "system" {
    fn GetExtendedTcpTable(table: *mut c_void, size: *mut u32, ordered: i32,
        family: u32, table_class: i32, reserved: u32) -> u32;
}

type Handle = *mut c_void;

#[repr(C)]
struct ProcessEntry {
    size: u32,
    usage: u32,
    pid: u32,
    default_heap: usize,
    module_id: u32,
    threads: u32,
    parent_pid: u32,
    priority: i32,
    flags: u32,
    exe: [u16; 260],
}

#[link(name = "kernel32")]
extern "system" {
    fn OpenProcess(access: u32, inherit: i32, pid: u32) -> Handle;
    fn CloseHandle(handle: Handle) -> i32;
    fn WaitForSingleObject(handle: Handle, milliseconds: u32) -> u32;
    fn GetExitCodeProcess(handle: Handle, code: *mut u32) -> i32;
    fn QueryFullProcessImageNameW(handle: Handle, flags: u32, name: *mut u16, size: *mut u32) -> i32;
    fn CreateToolhelp32Snapshot(flags: u32, pid: u32) -> Handle;
    fn Process32FirstW(snapshot: Handle, entry: *mut ProcessEntry) -> i32;
    fn Process32NextW(snapshot: Handle, entry: *mut ProcessEntry) -> i32;
}

struct OwnedHandle {
    raw: usize,
    pid: u32,
}

impl Drop for OwnedHandle {
    fn drop(&mut self) {
        unsafe { CloseHandle(self.raw as Handle); }
    }
}

impl OwnedHandle {
    fn open(pid: u32) -> io::Result<Self> {
        // Только чтение состояния и ожидание. Нет PROCESS_TERMINATE или прав записи.
        let raw = unsafe { OpenProcess(0x1000 | 0x100000, 0, pid) };
        if raw.is_null() { return Err(io::Error::last_os_error()); }
        Ok(Self { raw: raw as usize, pid })
    }

    fn exit_code(&self) -> io::Result<Option<u32>> {
        match unsafe { WaitForSingleObject(self.raw as Handle, 0) } {
            0x102 => Ok(None),
            0 => {
                let mut code = 0;
                if unsafe { GetExitCodeProcess(self.raw as Handle, &mut code) } == 0 {
                    return Err(io::Error::last_os_error());
                }
                Ok(Some(code))
            }
            _ => Err(io::Error::last_os_error()),
        }
    }

    fn matches_image(&self, expected: &Path) -> io::Result<bool> {
        let mut name = vec![0u16; 32768];
        let mut size = name.len() as u32;
        if unsafe { QueryFullProcessImageNameW(self.raw as Handle, 0, name.as_mut_ptr(), &mut size) } == 0 {
            return Err(io::Error::last_os_error());
        }
        let found = String::from_utf16(&name[..size as usize])
            .map_err(|_| io::Error::other("Путь собственного ядра не подтверждён."))?;
        Ok(std::fs::canonicalize(found)? == std::fs::canonicalize(expected)?)
    }
}

static WRAPPER: OnceLock<OwnedHandle> = OnceLock::new();
static SERVER: OnceLock<OwnedHandle> = OnceLock::new();

fn parent_of(pid: u32) -> io::Result<u32> {
    let snapshot = unsafe { CreateToolhelp32Snapshot(2, 0) };
    if snapshot as isize == -1 { return Err(io::Error::last_os_error()); }
    let guard = OwnedHandle { raw: snapshot as usize, pid: 0 };
    let mut entry: ProcessEntry = unsafe { std::mem::zeroed() };
    entry.size = std::mem::size_of::<ProcessEntry>() as u32;
    let mut available = unsafe { Process32FirstW(guard.raw as Handle, &mut entry) };
    while available != 0 {
        if entry.pid == pid { return Ok(entry.parent_pid); }
        available = unsafe { Process32NextW(guard.raw as Handle, &mut entry) };
    }
    Err(io::Error::other("Собственный процесс ядра не найден в снимке Windows."))
}

pub fn pin_wrapper(pid: u32) -> io::Result<()> {
    WRAPPER.set(OwnedHandle::open(pid)?)
        .map_err(|_| io::Error::other("Процесс запуска ядра уже привязан."))
}

pub fn pin_server(pid: u32, expected: &Path) -> io::Result<()> {
    let wrapper = WRAPPER.get().ok_or_else(|| io::Error::other("Нет собственного процесса запуска."))?;
    let process = OwnedHandle::open(pid)?;
    // В one-file PyInstaller HTTP обслуживает дочерний процесс загрузчика.
    if (pid != wrapper.pid && parent_of(pid)? != wrapper.pid) || !process.matches_image(expected)? {
        return Err(io::Error::other("HTTP-процесс не принадлежит запущенному ядру."));
    }
    SERVER.set(process).map_err(|_| io::Error::other("HTTP-процесс ядра уже привязан."))
}

pub fn server_running() -> bool {
    SERVER.get().is_some_and(|process| matches!(process.exit_code(), Ok(None)))
        && WRAPPER.get().is_some_and(|process| matches!(process.exit_code(), Ok(None)))
}

pub fn connection_is_owned_server(stream: &TcpStream) -> bool {
    let Some(server) = SERVER.get() else { return false; };
    if !matches!(server.exit_code(), Ok(None)) { return false; }
    let (Ok(SocketAddr::V4(client)), Ok(SocketAddr::V4(peer))) = (stream.local_addr(), stream.peer_addr()) else {
        return false;
    };
    let mut size = 0;
    // AF_INET=2, TCP_TABLE_OWNER_PID_ALL=5: сигнатура сверена с windows-sys 0.61.2.
    if unsafe { GetExtendedTcpTable(std::ptr::null_mut(), &mut size, 0, 2, 5, 0) } != 122
        || !(4..=16_777_216).contains(&size) { return false; }
    let mut table = vec![0u8; size as usize];
    if unsafe { GetExtendedTcpTable(table.as_mut_ptr() as *mut c_void, &mut size, 0, 2, 5, 0) } != 0
        || size < 4 || size as usize > table.len() { return false; }
    let count = unsafe { std::ptr::read_unaligned(table.as_ptr() as *const u32) } as usize;
    let row_size = std::mem::size_of::<TcpOwnerRow>();
    if count > (size as usize - 4) / row_size { return false; }
    for index in 0..count {
        let row = unsafe { std::ptr::read_unaligned(table.as_ptr().add(4 + index * row_size) as *const TcpOwnerRow) };
        if row.state == 5 && row.owner_pid == server.pid
            && row.local_addr == u32::from_ne_bytes(peer.ip().octets())
            && (row.local_port as u16).to_be() == peer.port()
            && row.remote_addr == u32::from_ne_bytes(client.ip().octets())
            && (row.remote_port as u16).to_be() == client.port() {
            return true;
        }
    }
    false
}

pub fn exit_state() -> Option<bool> {
    let wrapper = WRAPPER.get()?.exit_code().ok()??;
    let server = SERVER.get()?.exit_code().ok()??;
    Some(wrapper == 0 && server == 0)
}
