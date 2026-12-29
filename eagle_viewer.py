#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import hashlib, json, mimetypes, os, re, shutil, sqlite3, stat, struct
import subprocess, sys, tempfile, threading, time, traceback, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

import os as _os_g, sys as _sys_g
if _sys_g.stdout is None:
    _sys_g.stdout = open(_os_g.devnull, 'w', encoding='utf-8')
if _sys_g.stderr is None:
    _sys_g.stderr = open(_os_g.devnull, 'w', encoding='utf-8')

try:
    from PIL import Image, ImageOps, features as pil_features
    HAS_PILLOW, HAS_WEBP = True, bool(pil_features.check("webp"))
except ImportError:
    HAS_PILLOW, HAS_WEBP = False, False

FFMPEG_BIN = shutil.which("ffmpeg")
try:
    import cv2
    HAS_CV2 = True
except ImportError:
    HAS_CV2 = False
HAS_VTHUMB = bool(FFMPEG_BIN or HAS_CV2)

try:
    from send2trash import send2trash as _send2trash
except ImportError:
    _send2trash = None

for _e, _m in {".webp":"image/webp",".avif":"image/avif",".svg":"image/svg+xml",".jfif":"image/jpeg",".ico":"image/x-icon",".mp4":"video/mp4",".webm":"video/webm",".mov":"video/quicktime",".m4v":"video/mp4"}.items():
    mimetypes.add_type(_m, _e)

IMAGE_EXTS = {".jpg",".jpeg",".png",".gif",".webp",".svg",".bmp",".avif",".ico",".jfif",".tif",".tiff"}
VIDEO_EXTS = {".mp4",".webm",".mov",".m4v"}
ALL_EXTS = IMAGE_EXTS | VIDEO_EXTS

ROOT_DIR = os.path.realpath(sys.argv[1] if len(sys.argv) > 1 else os.getcwd())
if not os.path.isdir(ROOT_DIR):
    print(f"错误：目录不存在 -> {ROOT_DIR}"); sys.exit(1)

DIR_HASH = hashlib.md5(ROOT_DIR.encode("utf-8")).hexdigest()[:12]
CACHE_ROOT = os.path.join(tempfile.gettempdir(), f"eagle_viewer_cache_{DIR_HASH}")
THUMB_DIR = os.path.join(CACHE_ROOT, "thumbs")
DB_PATH = os.path.join(CACHE_ROOT, "meta.db")
os.makedirs(THUMB_DIR, exist_ok=True)
DB_LOCK = threading.Lock()
THUMB_SEM = threading.BoundedSemaphore(max(2, os.cpu_count() or 4))

def fmt_bytes(b: int) -> str:
    if b < 1024: return f"{b} B"
    if b < 1048576: return f"{b/1024:.1f} KB"
    if b < 1073741824: return f"{b/1048576:.2f} MB"
    return f"{b/1073741824:.2f} GB"

# __MEM_PATCHED__
def _state_path():
    return os.path.join(ROOT_DIR, ".eagle_viewer_state.json")

def load_state():
    sp = _state_path()
    try:
        if os.path.isfile(sp):
            with open(sp, "r", encoding="utf-8") as f:
                d = json.load(f)
                return d if isinstance(d, dict) else {}
    except Exception:
        pass
    return {}

def save_state(d):
    if not isinstance(d, dict):
        return False
    sp = _state_path()
    tmp = sp + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, sp)
        return True
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False

def init_db():
    with sqlite3.connect(DB_PATH, timeout=10.0) as c:
        c.execute("CREATE TABLE IF NOT EXISTS meta(path TEXT PRIMARY KEY,size INT,mtime INT,w INT,h INT)")
        c.commit()

def load_dims():
    with DB_LOCK:
        try:
            with sqlite3.connect(DB_PATH, timeout=10.0) as c:
                return {r[0]: (r[1], r[2], r[3], r[4]) for r in c.execute("SELECT path,size,mtime,w,h FROM meta")}
        except Exception: return {}

def save_dims(rows):
    if not rows: return
    with DB_LOCK:
        try:
            with sqlite3.connect(DB_PATH, timeout=10.0) as c:
                c.executemany("INSERT OR REPLACE INTO meta(path,size,mtime,w,h) VALUES(?,?,?,?,?)", rows)
                c.commit()
        except Exception: pass

def del_dims(rels):
    if not rels: return
    with DB_LOCK:
        try:
            with sqlite3.connect(DB_PATH, timeout=10.0) as c:
                c.executemany("DELETE FROM meta WHERE path=?", [(p,) for p in rels])
                c.commit()
        except Exception: pass

def perm_delete(paths):
    valid = [os.path.normpath(p) for p in paths if os.path.isfile(p)]
    deleted, failed, freed, err = [], [], 0, ""
    for p in valid:
        try: sz = os.path.getsize(p)
        except OSError: sz = 0
        try:
            os.remove(p); deleted.append(p); freed += sz
        except PermissionError:
            try:
                os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
                os.remove(p); deleted.append(p); freed += sz
            except Exception as e: failed.append(p); err = str(e)
        except Exception as e: failed.append(p); err = str(e)
    return deleted, failed, freed, err

def trash_files(paths):
    valid = [os.path.normpath(p) for p in paths if os.path.isfile(p)]
    if not valid: return [], [], "没有有效文件"
    if _send2trash and (os.name != "nt" or len(valid) <= 20):
        d, f, err = [], [], ""
        for p in valid:
            try: _send2trash(p); d.append(p)
            except Exception as e: f.append(p); err = str(e)
        return d, f, err
    if os.name == "nt":
        err = ""
        try:
            import ctypes
            from ctypes import wintypes
            class SHFILEOPSTRUCTW(ctypes.Structure):
                _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", ctypes.c_void_p),
                            ("pTo", ctypes.c_void_p), ("fFlags", wintypes.WORD), ("fAnyOperationsAborted", wintypes.BOOL),
                            ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]
            s32 = ctypes.WinDLL("shell32", use_last_error=True)
            s32.SHFileOperationW.argtypes = [ctypes.POINTER(SHFILEOPSTRUCTW)]
            s32.SHFileOperationW.restype = ctypes.c_int
            for i in range(0, len(valid), 200):
                raw = "\0".join(valid[i:i+200])
                buf = ctypes.create_unicode_buffer(raw, len(raw) + 2)
                op = SHFILEOPSTRUCTW(None, 3, ctypes.cast(buf, ctypes.c_void_p), None, 0x0454, 0, None, None)
                ret = s32.SHFileOperationW(ctypes.byref(op))
                if ret != 0: err = f"SHFileOperationW 错误码 {ret}"
        except Exception as e: err = str(e)
        d = [p for p in valid if not os.path.exists(p)]
        f = [p for p in valid if os.path.exists(p)]
        if f and len(f) <= 50:
            still = []
            for p in f:
                try:
                    esc = p.replace("'", "''")
                    ps = f"Add-Type -AssemblyName Microsoft.VisualBasic;[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile('{esc}','OnlyErrorDialogs','SendToRecycleBin')"
                    r = subprocess.run(["powershell","-NoProfile","-Command",ps], capture_output=True, text=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
                    if r.returncode == 0 and not os.path.exists(p): d.append(p)
                    else: still.append(p); err = r.stderr.strip() or err
                except Exception as e: still.append(p); err = str(e)
            f = still
        return d, f, err
    if sys.platform == "darwin":
        err = ""
        try:
            items = ",".join('POSIX file "' + p.replace("\\","\\\\").replace('"','\\"') + '"' for p in valid)
            subprocess.run(["osascript","-e",f'tell application "Finder" to delete {{{items}}}'], check=True, timeout=30)
        except Exception as e: err = str(e)
        return [p for p in valid if not os.path.exists(p)], [p for p in valid if os.path.exists(p)], err
    cmd = shutil.which("gio") or shutil.which("trash-put")
    if cmd:
        args = ([cmd,"trash"] if os.path.basename(cmd)=="gio" else [cmd]) + valid
        subprocess.run(args, timeout=30)
        return [p for p in valid if not os.path.exists(p)], [p for p in valid if os.path.exists(p)], ""
    return [], valid, "未找到回收站工具，请 pip install send2trash"

def pick_folder(init_dir=""):
    init_dir = (init_dir or "").strip()
    if not os.path.isdir(init_dir): init_dir = ROOT_DIR
    if os.name == "nt":
        esc = init_dir.replace("'", "''")
        ps = f"[Console]::OutputEncoding=[Text.Encoding]::UTF8;Add-Type -AssemblyName System.Windows.Forms;$o=New-Object Windows.Forms.Form;$o.TopMost=$true;$d=New-Object Windows.Forms.FolderBrowserDialog;$d.Description='选择目标文件夹';$d.ShowNewFolderButton=$true;$d.SelectedPath='{esc}';if($d.ShowDialog($o) -eq 'OK'){{Write-Output $d.SelectedPath}};$o.Dispose()"
        try:
            r = subprocess.run(["powershell","-NoProfile","-Sta","-Command",ps], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, creationflags=subprocess.CREATE_NO_WINDOW)
            return True, r.stdout.strip()
        except Exception as e: return False, str(e)
    if sys.platform == "darwin":
        r = subprocess.run(["osascript","-e",'POSIX path of (choose folder with prompt "选择目标文件夹")'], capture_output=True, text=True, timeout=120)
        return True, r.stdout.strip() if r.returncode == 0 else ""
    if shutil.which("zenity"):
        r = subprocess.run(["zenity","--file-selection","--directory",f"--filename={init_dir}/"], capture_output=True, text=True, timeout=120)
        return True, r.stdout.strip() if r.returncode == 0 else ""
    return False, "请直接粘贴目标文件夹路径"

def copy_to_dir(abs_paths, target_dir):
    target_dir = os.path.normpath((target_dir or "").strip().strip('"').strip("'"))
    if not target_dir or not os.path.isabs(target_dir):
        return {"ok": False, "message": "请先设置有效的目标文件夹绝对路径"}
    try: os.makedirs(target_dir, exist_ok=True)
    except Exception as e: return {"ok": False, "message": f"无法创建目标文件夹：{e}"}
    copied = skipped = failed = 0; done = []; err = ""
    for src in abs_paths:
        if not os.path.isfile(src): failed += 1; continue
        name = os.path.basename(src); dst = os.path.join(target_dir, name)
        try:
            if os.path.exists(dst):
                if os.path.realpath(src) == os.path.realpath(dst): skipped += 1; done.append(src); continue
                ss, ds = os.stat(src), os.stat(dst)
                if ss.st_size == ds.st_size and int(ss.st_mtime) == int(ds.st_mtime): skipped += 1; done.append(src); continue
                stem, ext = os.path.splitext(name); n = 1
                while os.path.exists(dst): dst = os.path.join(target_dir, f"{stem} ({n}){ext}"); n += 1
            shutil.copy2(src, dst); copied += 1; done.append(src)
        except Exception as e: failed += 1; err = err or f"{name}: {e}"
    lbl = os.path.basename(target_dir.rstrip("\\/")) or target_dir
    parts = [s for s in (f"新增 {copied}" if copied else "", f"跳过 {skipped}" if skipped else "", f"失败 {failed}" if failed else "") if s]
    return {"ok": failed == 0 or copied > 0 or skipped > 0, "done": done, "message": f"复制到「{lbl}」：" + ("，".join(parts) or "无") + (f"（{err}）" if err else "")}

def copy_to_clip(abs_paths):
    abs_paths = [os.path.normpath(p) for p in abs_paths if os.path.isfile(p)]
    if not abs_paths: return False, "没有有效文件"
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            u32, k32 = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)
            u32.OpenClipboard.argtypes = [wintypes.HWND]; u32.OpenClipboard.restype = wintypes.BOOL
            u32.EmptyClipboard.restype = wintypes.BOOL; u32.CloseClipboard.restype = wintypes.BOOL
            u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]; u32.SetClipboardData.restype = wintypes.HANDLE
            k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]; k32.GlobalAlloc.restype = wintypes.HGLOBAL
            k32.GlobalLock.argtypes = [wintypes.HGLOBAL]; k32.GlobalLock.restype = ctypes.c_void_p
            k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]; k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
            buf = struct.pack("<IiiII", 20, 0, 0, 0, 1) + ("\0".join(abs_paths) + "\0\0").encode("utf-16le")
            hg = k32.GlobalAlloc(0x0042, len(buf))
            if not hg: raise OSError("GlobalAlloc失败")
            ptr = k32.GlobalLock(hg)
            if not ptr: k32.GlobalFree(hg); raise OSError("GlobalLock失败")
            ctypes.memmove(ptr, buf, len(buf)); k32.GlobalUnlock(hg)
            ok = False
            for _ in range(10):
                if u32.OpenClipboard(None): ok = True; break
                time.sleep(0.03)
            if not ok: k32.GlobalFree(hg); raise OSError("剪贴板被占用")
            try:
                u32.EmptyClipboard()
                if not u32.SetClipboardData(15, hg): k32.GlobalFree(hg); raise OSError("SetClipboardData失败")
            finally: u32.CloseClipboard()
            return True, f"已复制 {len(abs_paths)} 个文件到剪贴板，可 Ctrl+V 粘贴"
        except Exception as e1:
            esc = ",".join("'" + p.replace("'", "''") + "'" for p in abs_paths)
            r = subprocess.run(["powershell","-NoProfile","-Sta","-Command",f"Set-Clipboard -LiteralPath @({esc})"], capture_output=True, text=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
            return (True, f"已复制 {len(abs_paths)} 个文件") if r.returncode == 0 else (False, r.stderr.strip() or str(e1))
    if sys.platform == "darwin":
        items = ",".join('POSIX file "' + p.replace("\\","\\\\").replace('"','\\"') + '"' for p in abs_paths)
        subprocess.run(["osascript","-e",f"set the clipboard to {{{items}}}"], check=True, timeout=10)
        return True, f"已复制 {len(abs_paths)} 个文件"
    uris = ("\n".join("file://" + quote(p) for p in abs_paths) + "\n").encode("utf-8")
    for c, a in (("xclip",["-selection","clipboard","-t","text/uri-list"]), ("wl-copy",["--type","text/uri-list"])):
        if shutil.which(c): subprocess.run([c]+a, input=uris, check=True, timeout=5); return True, f"已复制 {len(abs_paths)} 个文件"
    return False, "未找到剪贴板工具"

def scan_media(root_dir, recursive):
    t0 = time.perf_counter(); cached = load_dims(); out = []; stack = [root_dir]
    plen = len(root_dir.rstrip(os.sep)) + 1
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    nm = e.name
                    if nm.startswith("."): continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if recursive: stack.append(e.path)
                            continue
                        if not e.is_file(follow_symlinks=False): continue
                    except OSError: continue
                    dot = nm.rfind(".")
                    if dot == -1: continue
                    ext = nm[dot:].lower()
                    if ext not in ALL_EXTS: continue
                    try: st = e.stat(follow_symlinks=False)
                    except OSError: continue
                    rel = e.path[plen:].replace("\\", "/"); sz = st.st_size; mt = int(st.st_mtime)
                    c = cached.get(rel)
                    w, h = (c[2], c[3]) if (c and c[0] == sz and c[1] == mt) else (0, 0)
                    out.append([rel, sz, mt, 1 if ext in VIDEO_EXTS else 0, w, h])
        except OSError: continue
    print(f"[扫描完成] 子目录={recursive}，共 {len(out)} 项，耗时 {time.perf_counter()-t0:.2f}s", flush=True)
    return out

def make_img_thumb(abs_path, rel_path, ext, bucket):
    if not HAS_PILLOW or ext == ".svg": return None, None
    try: st = os.stat(abs_path)
    except OSError: return None, None
    h = hashlib.blake2b(f"img|{rel_path}|{st.st_mtime_ns}|{bucket}".encode(), digest_size=10).hexdigest()
    sd = os.path.join(THUMB_DIR, h[:2]); te, mi = (".webp","image/webp") if HAS_WEBP else (".jpg","image/jpeg")
    tp = os.path.join(sd, h + te)
    if os.path.isfile(tp): return tp, mi
    with THUMB_SEM:
        if os.path.isfile(tp): return tp, mi
        os.makedirs(sd, exist_ok=True); tmp = f"{tp}.{threading.get_ident()}.tmp"
        try:
            with Image.open(abs_path) as im:
                im = ImageOps.exif_transpose(im); ow, oh = im.size
                if getattr(im, "is_animated", False): im.seek(0)
                if max(im.size) > bucket: im.thumbnail((bucket, bucket), Image.Resampling.BILINEAR)
                if HAS_WEBP:
                    if im.mode not in ("RGB","RGBA"): im = im.convert("RGBA" if (im.mode in ("LA","P") and "transparency" in im.info) else "RGB")
                    im.save(tmp, format="WEBP", quality=78, method=0)
                else:
                    if im.mode in ("RGBA","LA","P"):
                        bg = Image.new("RGB", im.size, (35,36,40)); rg = im.convert("RGBA"); bg.paste(rg, mask=rg.split()[-1]); im = bg
                    elif im.mode != "RGB": im = im.convert("RGB")
                    im.save(tmp, format="JPEG", quality=82)
            os.replace(tmp, tp); save_dims([(rel_path, st.st_size, int(st.st_mtime), ow, oh)]); return tp, mi
        except Exception:
            if os.path.exists(tmp):
                try: os.remove(tmp)
                except OSError: pass
            return None, None

def make_vid_thumb(abs_path, rel_path, bucket=400):
    if not HAS_VTHUMB: return None
    try: st = os.stat(abs_path)
    except OSError: return None
    h = hashlib.blake2b(f"vid|{rel_path}|{st.st_mtime_ns}|{bucket}".encode(), digest_size=10).hexdigest()
    sd = os.path.join(THUMB_DIR, h[:2]); tp = os.path.join(sd, h + ".jpg")
    if os.path.isfile(tp): return tp
    with THUMB_SEM:
        if os.path.isfile(tp): return tp
        os.makedirs(sd, exist_ok=True); tmp = f"{tp}.{threading.get_ident()}.tmp.jpg"
        try:
            ok = False
            if FFMPEG_BIN:
                kw = {"stdout":subprocess.DEVNULL,"stderr":subprocess.DEVNULL,"timeout":8}
                if os.name == "nt": kw["creationflags"] = subprocess.CREATE_NO_WINDOW
                for ss in ("0.2", "0"):
                    subprocess.run([FFMPEG_BIN,"-hide_banner","-loglevel","error","-y","-ss",ss,"-i",abs_path,"-frames:v","1","-vf",f"scale='min({bucket},iw)':-2","-f","image2","-q:v","5",tmp], **kw)
                    if os.path.isfile(tmp) and os.path.getsize(tmp) > 0: ok = True; break
            elif HAS_CV2:
                cap = cv2.VideoCapture(abs_path)
                if cap.isOpened():
                    tot = cap.get(cv2.CAP_PROP_FRAME_COUNT)
                    if tot > 5: cap.set(cv2.CAP_PROP_POS_FRAMES, min(5, int(tot*0.1)))
                    ret, fr = cap.read(); cap.release()
                    if ret and fr is not None:
                        fh, fw = fr.shape[:2]; save_dims([(rel_path, st.st_size, int(st.st_mtime), fw, fh)])
                        sc = min(1.0, bucket/max(fw, fh))
                        if sc < 1.0: fr = cv2.resize(fr, (max(1,int(fw*sc)), max(1,int(fh*sc))))
                        re_, buf = cv2.imencode(".jpg", fr, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
                        if re_:
                            with open(tmp, "wb") as f: f.write(buf.tobytes()); ok = True
            if ok and os.path.isfile(tmp) and os.path.getsize(tmp) > 0: os.replace(tmp, tp); return tp
        except Exception: pass
        if os.path.exists(tmp):
            try: os.remove(tmp)
            except OSError: pass
        return None

HTML = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Eagle 风格高速缩略图浏览器</title><style>
:root{--bg:#18191b;--el:#232428;--bd:#32343a;--tx:#e6e8ec;--mu:#8b909a;--ac:#3b82f6;--gn:#16a34a;--wn:#d97706;--dn:#dc2626;--hdr:#1f2024f2;--tb2:#17191db8;--inp:#2a2c32;--ibd:#393c44;--hv:#343740;--pop:#23252b;--cap:#d6dae2;--ck1:#25272c;--ck2:#1e2024;--wtx:#fcd34d;--otx:#93c5fd}
:root[data-theme="black"]{--bg:#000;--el:#0d0d0f;--bd:#222;--hdr:#050505f2;--tb2:#000000cc;--inp:#141416;--ibd:#28282c;--hv:#222226;--pop:#111113;--ck1:#18181b;--ck2:#09090b}
:root[data-theme="gray"]{--bg:#3d4047;--el:#494d56;--bd:#5c616c;--tx:#f3f4f6;--mu:#c4c9d4;--hdr:#34373ef2;--tb2:#2e3137cc;--inp:#464a53;--ibd:#5c616c;--hv:#535863;--pop:#383b42;--cap:#f3f4f6;--ck1:#565a64;--ck2:#444850}
:root[data-theme="navy"]{--bg:#0f172a;--el:#172136;--bd:#28354f;--tx:#e2e8f0;--mu:#94a3b8;--hdr:#0b1222f2;--tb2:#080e1ccc;--inp:#1b2740;--ibd:#2c3b59;--hv:#243352;--pop:#131d31;--cap:#e2e8f0;--ck1:#1f2c46;--ck2:#151f33}
:root[data-theme="light"]{--bg:#f4f5f7;--el:#fff;--bd:#d8dce3;--tx:#1f2329;--mu:#646a73;--hdr:#fffffff2;--tb2:#eef0f4eb;--inp:#fff;--ibd:#cfd5de;--hv:#e9edf2;--pop:#fff;--cap:#1f2329;--ck1:#e6e8ec;--ck2:#fff;--wtx:#b45309;--otx:#2563eb}
:root[data-theme="warm"]{--bg:#f2ede4;--el:#faf7f2;--bd:#dcd2c3;--tx:#3b3126;--mu:#7d6e5d;--hdr:#f7f3ecf2;--tb2:#eae2d5eb;--inp:#faf7f2;--ibd:#d4c8b6;--hv:#e8dfd1;--pop:#fbf8f3;--cap:#3b3126;--ck1:#e5dfd4;--ck2:#faf7f2;--wtx:#b45309;--otx:#2563eb}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--tx);font:13px -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;overflow-x:hidden;transition:background .15s,color .15s}
.hdr{position:sticky;top:0;z-index:100;background:var(--hdr);backdrop-filter:blur(12px);border-bottom:1px solid var(--bd)}
.tb{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;padding:8px 16px}
.tbar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:6px 16px 8px;border-top:1px solid var(--bd);background:var(--tb2);font-size:12px}
.grp{display:flex;align-items:center;gap:7px}.brand{display:flex;align-items:center;gap:7px;font-weight:600;max-width:220px}
.dot{width:10px;height:10px;border-radius:3px;background:linear-gradient(135deg,#3b82f6,#06b6d4);flex-shrink:0}
.fn{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.cnt{color:var(--mu);font-size:12px;padding:2px 8px;border-radius:10px;background:var(--inp);border:1px solid var(--ibd)}
input[type=text],select,.btn{height:30px;background:var(--inp);color:var(--tx);border:1px solid var(--ibd);border-radius:6px;padding:0 9px;font-size:12px;outline:none}
.tbar input{flex:1;min-width:200px;max-width:560px;height:28px;font-family:Consolas,"Microsoft YaHei",monospace}
.btn{display:inline-flex;align-items:center;gap:4px;cursor:pointer;user-select:none;white-space:nowrap}.btn.sm{height:28px}
.btn:hover{background:var(--hv)}.btn.on{background:#3b82f630;border-color:var(--ac);color:var(--otx)}
.btn.pri{background:var(--ac);border-color:var(--ac);color:#fff}.btn.ok{background:var(--gn);border-color:var(--gn);color:#fff;font-weight:600}
.btn.wn{background:#d9770628;border-color:#f59e0b88;color:var(--wtx)}.btn.wn:hover{background:var(--wn);color:#fff}
.btn.dn{background:var(--dn);border-color:#ef4444;color:#fff;font-weight:600}.btn.dn:hover{background:#b91c1c}
.seg{display:inline-flex;border-radius:6px;overflow:hidden;border:1px solid var(--ibd)}
.seg button{height:28px;padding:0 9px;border:none;background:var(--inp);color:var(--mu);font-size:12px;cursor:pointer}
.seg button+button{border-left:1px solid var(--ibd)}.seg button.on{background:var(--ac);color:#fff}
.zm{display:flex;align-items:center;gap:6px;background:var(--inp);border:1px solid var(--ibd);border-radius:6px;padding:0 9px;height:30px}
.zm span{font-size:11px;color:var(--mu);min-width:36px;text-align:right}.zm button{background:none;border:none;color:var(--mu);cursor:pointer;font-size:15px}
input[type=range]{-webkit-appearance:none;width:105px;height:4px;background:var(--ibd);border-radius:2px;cursor:pointer}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:14px;height:14px;border-radius:50%;background:var(--ac);border:2px solid #fff}
.main{padding:14px 16px 96px}#gallery{position:relative;width:100%}
.card{position:absolute;top:0;left:0;cursor:pointer;user-select:none;will-change:transform}
.tw{position:relative;width:100%;overflow:hidden;border-radius:8px;background:var(--el);border:2px solid transparent}
.chk .tw{background:conic-gradient(var(--ck1) 90deg,var(--ck2) 90deg 180deg,var(--ck1) 180deg 270deg,var(--ck2) 270deg) 0 0/16px 16px}
.card:hover .tw{border-color:#3b82f6aa}.card.sel .tw{border-color:#3b82f6;box-shadow:0 0 0 2px #3b82f660}.card.cp .tw{border-color:#22c55ec8}
.tw img,.tw video{display:block;width:100%;height:100%;object-fit:cover}.gm .tw{padding:6px}.gm .tw img,.gm .tw video{object-fit:contain}
.vph{width:100%;height:100%;display:flex;align-items:center;justify-content:center;background:var(--el);color:var(--ac);font-size:26px}
.vdot{position:absolute;right:7px;bottom:7px;width:24px;height:24px;border-radius:50%;background:#000a;color:#fff;display:flex;align-items:center;justify-content:center;font-size:10px;padding-left:2px;z-index:2;pointer-events:none}
.bdg{position:absolute;top:6px;left:6px;padding:2px 5px;font-size:10px;font-weight:600;text-transform:uppercase;border-radius:4px;background:#000b;color:#fff;z-index:2;pointer-events:none}.bdg.v{background:#3b82f6d8}
.qc{position:absolute;top:6px;right:6px;z-index:3;height:24px;padding:0 8px;border:1px solid #fff3;border-radius:5px;background:#16a34ae6;color:#fff;font-size:11px;font-weight:600;cursor:pointer;opacity:0}
.card:hover .qc,.card.cp .qc{opacity:1}.qc:hover{background:#15803d}
.cap{padding:4px 3px 0;text-align:center;height:36px;overflow:hidden}
.cn{font-size:12px;color:var(--cap);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;line-height:18px}
.ci{font-size:11px;color:var(--mu);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;line-height:15px}
.nocap .cap{display:none}.st{display:flex;justify-content:center;padding:120px 20px;color:var(--mu)}
.sbar{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);display:none;align-items:center;gap:6px;padding:7px 11px;border-radius:10px;background:var(--pop);border:1px solid var(--bd);box-shadow:0 12px 32px #0004;z-index:500;max-width:96vw;overflow-x:auto}
.sbar.show{display:flex}
.ctx{position:fixed;display:none;min-width:225px;padding:5px;background:var(--pop);border:1px solid var(--bd);border-radius:8px;box-shadow:0 12px 30px #0005;z-index:1100;color:var(--tx)}
.ctx.open{display:block}.ci2{display:flex;justify-content:space-between;padding:7px 10px;border-radius:5px;cursor:pointer;font-size:12px}
.ci2:hover{background:var(--ac);color:#fff}.ci2.g{color:var(--gn)}.ci2.w{color:var(--wtx)}.ci2.r{color:var(--dn);font-weight:600}
.ci2.g:hover{background:var(--gn);color:#fff}.ci2.w:hover{background:var(--wn);color:#fff}.ci2.r:hover{background:var(--dn);color:#fff}.sep{height:1px;background:var(--bd);margin:4px}
.lb{position:fixed;inset:0;z-index:999;background:#0e0f11f2;display:none;flex-direction:column;user-select:none;color:#f3f4f6}.lb.open{display:flex}
.lbs{position:relative;flex:1;display:flex;align-items:center;justify-content:center;overflow:hidden;cursor:grab}
.lbs img,.lbs video{max-width:92vw;max-height:82vh;object-fit:contain;transform-origin:center}
.lbb{position:absolute;background:#26282ed0;color:#fff;border:1px solid #fff2;border-radius:50%;cursor:pointer;display:flex;align-items:center;justify-content:center;z-index:2}
.lbx{top:16px;right:20px;width:36px;height:36px;font-size:20px}.lbn{top:50%;transform:translateY(-50%);width:42px;height:42px;font-size:22px}.lbp{left:18px}.lbnx{right:18px}
.lbf{display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;padding:10px 20px;background:#18191c;border-top:1px solid #32343a;font-size:12px;color:#e6e8ec}
.lbf .btn{background:#2a2c32!important;border-color:#393c44!important;color:#e6e8ec!important}
.lbf .btn.ok{background:var(--gn)!important;color:#fff!important}.lbf .btn.dn{background:var(--dn)!important;color:#fff!important}.lbf .btn.wn{background:#d9770638!important;color:#fcd34d!important}
.mk{position:fixed;inset:0;z-index:1280;background:#0009;display:none;align-items:center;justify-content:center}.mk.open{display:flex}
.mb{width:400px;max-width:92vw;padding:20px;background:var(--pop);border:1px solid var(--bd);border-radius:12px;color:var(--tx)}.mb.perm{border-color:#ef4444}
.mt{font-size:15px;font-weight:600;margin-bottom:8px}.mb.perm .mt{color:var(--dn)}.md{font-size:12px;color:var(--mu);line-height:1.6;margin-bottom:16px;white-space:pre-line}
.ma{display:flex;justify-content:flex-end;gap:8px}
.tst{position:fixed;top:102px;left:50%;transform:translateX(-50%);background:var(--pop);color:var(--tx);border:1px solid var(--ac);padding:8px 16px;border-radius:8px;font-size:12px;opacity:0;pointer-events:none;transition:.18s;z-index:1350;box-shadow:0 8px 24px #0004}
.tst.ok{border-color:var(--gn)}.tst.err{border-color:var(--dn)}.tst.show{opacity:1}

.card.bmk .tw{border-color:#f59e0b!important;box-shadow:0 0 0 2px #f59e0b66!important}
.bmk-tag{position:absolute;bottom:6px;left:6px;z-index:3;padding:2px 6px;border-radius:4px;background:#f59e0b;color:#111;font-size:10px;font-weight:700;pointer-events:none}
.card.flash .tw{box-shadow:0 0 0 4px #3b82f6!important;transition:box-shadow .2s}
.btn.bmkb{background:#f59e0b26!important;border-color:#f59e0b99!important;color:#fbbf24!important}
:root[data-theme="light"] .btn.bmkb,:root[data-theme="warm"] .btn.bmkb{color:#b45309!important}
</style></head><body>
<div class="hdr"><div class="tb">
  <div class="grp"><div class="brand"><span class="dot"></span><span class="fn" id="fn">加载中...</span></div><span class="cnt" id="cnt">0 项</span><button class="btn" id="bRec">子目录</button></div>
  <div class="grp"><input type="text" id="q" placeholder="搜索文件名..." style="width:150px"><select id="flt"><option value="all">全部格式</option></select><select id="srt"><option value="name">按名称</option><option value="mtime">按修改时间</option><option value="size">按大小</option></select><button class="btn" id="sdir">↑</button></div>
  <div class="grp">
    <div class="seg"><button data-l="justified">自适应</button><button data-l="masonry">瀑布流</button><button data-l="grid">网格</button></div>
    <div class="zm"><button id="zmOut">−</button><input type="range" id="sz" min="80" max="560" step="10" value="200"><button id="zmIn">+</button><span id="szv">200px</span></div>
    <select id="thm" title="切换显示模式"><option value="dark">深空黑</option><option value="black">纯黑</option><option value="gray">中性灰</option><option value="navy">午夜蓝</option><option value="light">纯净白</option><option value="warm">暖纸色</option></select>
    <button class="btn" id="bCap">信息</button><button class="btn" id="bChk">棋盘格</button><button class="btn" id="bRef">↻</button>
  </div>
</div>
<div class="tbar">
  <span style="color:var(--otx);font-weight:600">复制到目标文件夹：</span>
  <input type="text" id="td" placeholder="点右侧「浏览」选择，或直接粘贴路径...">
  <button class="btn sm pri" id="bPick">浏览...</button><button class="btn sm" id="bOpen">打开目标</button>
  <span id="tstat" style="color:var(--gn);font-weight:600;margin-left:auto"></span>
</div></div>
<main class="main"><div id="st" class="st">正在扫描目录...</div><div id="gallery"></div></main>
<div class="sbar" id="sbar">
  <span id="scnt" style="font-weight:600;color:var(--tx);padding-right:4px"></span>
  <button class="btn ok" id="sSend">复制到目标</button><button class="btn" id="sCopy">剪贴板</button><button class="btn" id="sRev">定位</button>
  <button class="btn wn" id="sTrash">回收站 (Del)</button><button class="btn dn" id="sPerm">永久删除</button><button class="btn" id="sClr">取消</button>
</div>
<div class="ctx" id="ctx">
  <div class="ci2 g" id="cSend"><span>复制到目标文件夹</span><span>一键</span></div>
  <div class="ci2" id="cCopy"><span>复制到剪贴板</span><span>Ctrl+C</span></div>
  <div class="ci2" id="cOpen"><span>打开查看窗口</span><span>双击</span></div><div class="sep"></div>
  <div class="ci2" id="cRev"><span>在文件夹中定位</span></div><div class="ci2" id="cPath"><span>复制完整路径</span></div><div class="sep"></div>
  <div class="ci2 w" id="cTrash"><span>移入回收站</span><span>Delete</span></div>
  <div class="ci2 r" id="cPerm"><span>永久删除（释放空间）</span><span>Shift+Del</span></div>
</div>
<div class="lb" id="lb"><div class="lbs" id="lbs"><button class="lbb lbx" id="lbX">×</button><button class="lbb lbp lbn" id="lbP">‹</button><button class="lbb lbnx lbn" id="lbN">›</button></div>
  <div class="lbf"><strong id="lbT"></strong><div class="grp" style="flex-wrap:wrap;color:#9ca3af">
    <span id="lbD"></span><span id="lbS"></span><span id="lbI"></span>
    <button class="btn ok" id="lSend">复制到目标</button><button class="btn" id="lCopy">剪贴板</button><button class="btn" id="lRev">定位</button>
    <button class="btn wn" id="lTrash">回收站 (Del)</button><button class="btn dn" id="lPerm">永久删除</button>
  </div></div>
</div>
<div class="mk" id="mk"><div class="mb" id="mb"><div class="mt" id="mt"></div><div class="md" id="md"></div>
  <div class="ma"><button class="btn" id="mNo">取消 (Esc)</button><button class="btn dn" id="mYes">确认 (Enter)</button></div>
</div></div>
<div class="tst" id="tst"></div>
<script>
(()=>{
const SK="ev_v12",GAP=12,CH=38,OV=600,$=i=>document.getElementById(i);
let p={size:200,layout:"grid",cap:true,chk:false,rec:false,sort:"name",asc:true,td:"",thm:"dark"};
try{Object.assign(p,JSON.parse(localStorage.getItem(SK)||"{}"))}catch{}
let root="",hasP=false,hasV=false,all=[],flt=[],ld=null,mt=new Map(),rs=0,rl=0,dr=0,pd=[],pt=0;
let sel=new Set(),cp=new Set(),last=-1,ci=-1,pdel=null,lbi=-1,sc=1,lx=0,ly=0,drag=false,dx=0,dy=0;
const vcache=new Map(),vq=[];let vact=0,vps=false;
const save=()=>localStorage.setItem(SK,JSON.stringify(p));
const tst=(m,k="")=>{const t=$("tst");t.textContent=m;t.className="tst "+k+" show";clearTimeout(t._t);t._t=setTimeout(()=>t.classList.remove("show"),2500)};
const ep=r=>r.split("/").map(encodeURIComponent).join("/");
const murl=i=>"/media/"+ep(i.path);
const turl=i=>(!hasP||i.type===1||i.ext===".svg")?murl(i):`/thumb/${ep(i.path)}?s=${p.size<=260?360:640}&v=${i.mtime}`;
const fpath=r=>{const s=root.includes("\\")?"\\":"/";return root.replace(/[\\/]+$/,"")+s+r.replace(/\//g,s)};
const fb=b=>b<1024?b+" B":b<1048576?(b/1024).toFixed(1)+" KB":b<1073741824?(b/1048576).toFixed(2)+" MB":(b/1073741824).toFixed(2)+" GB";
const rat=i=>Math.min(3.2,Math.max(.45,(i.w>0&&i.h>0)?i.w/i.h:(i.r>0?i.r:(i.type===1?1.77:1))));
const qdim=(it,w,h)=>{pd.push([it.path,it.size,it.mtime,w,h]);if(pt)return;pt=setTimeout(()=>{pt=0;if(!pd.length)return;fetch("/api/dims",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(pd.splice(0,500))}).catch(()=>{})},1000)};

function pump(){while(vact<3&&vq.length){const j=vq.shift();if(!j.el.isConnected)continue;if(vcache.has(j.it.path)){j.cb(vcache.get(j.it.path),0,0);continue}
  vact++;capV(j.it,(u,w,h)=>{vact--;if(u)j.cb(u,w,h);pump()})}}
function enqV(it,el,cb){vq.push({it,el,cb});if(!vps){vps=true;queueMicrotask(()=>{vps=false;pump()})}}
function capV(it,done){const v=document.createElement("video");v.muted=true;v.playsInline=true;v.preload="metadata";let ok=false;
  const fin=(u,w,h)=>{if(ok)return;ok=true;clearTimeout(tm);v.pause();v.removeAttribute("src");v.load();done(u,w,h)};
  const tm=setTimeout(()=>fin(null,0,0),4500);
  v.onerror=()=>fin(null,0,0);v.onloadedmetadata=()=>{try{v.currentTime=Math.min(.2,(isFinite(v.duration)&&v.duration)?v.duration*.2:.1)}catch{fin(null,0,0)}};
  v.onseeked=()=>{const w=v.videoWidth,h=v.videoHeight;if(!w||!h)return fin(null,0,0);
    try{const s=Math.min(1,360/Math.max(w,h)),c=document.createElement("canvas");c.width=Math.max(1,Math.round(w*s));c.height=Math.max(1,Math.round(h*s));
      c.getContext("2d").drawImage(v,0,0,c.width,c.height);c.toBlob(b=>{if(!b)return fin(null,w,h);const u=URL.createObjectURL(b);
      if(vcache.size>1500){const k=vcache.keys().next().value;URL.revokeObjectURL(vcache.get(k));vcache.delete(k)}vcache.set(it.path,u);fin(u,w,h)},"image/jpeg",.78)}catch{fin(null,w,h)}};
  v.src=murl(it)}

const gal=$("gallery"),stb=$("st"),lb=$("lb"),lbs=$("lbs"),ctx=$("ctx"),mk=$("mk");
const syncUI=()=>{document.documentElement.dataset.theme=p.thm||"dark";$("thm").value=p.thm||"dark";
  $("sz").value=p.size;$("szv").textContent=p.size+"px";$("srt").value=p.sort;$("sdir").textContent=p.asc?"↑":"↓";$("td").value=p.td||"";
  $("bRec").classList.toggle("on",p.rec);$("bCap").classList.toggle("on",p.cap);$("bChk").classList.toggle("on",p.chk);
  gal.className=(p.cap?"":"nocap ")+(p.chk?"chk ":"")+(p.layout==="grid"?"gm":"");
  document.querySelectorAll(".seg button").forEach(b=>b.classList.toggle("on",b.dataset.l===p.layout));updCp()};
const updCp=()=>{$("tstat").textContent=cp.size?`本次已复制 ${cp.size} 项`:"";mt.forEach(({el,cb},i)=>{const it=flt[i];if(!it)return;const d=cp.has(it.path);el.classList.toggle("cp",d);if(cb)cb.textContent=d?"✓ 已复制":"复制"})};
const updSel=()=>{mt.forEach(({el},i)=>{const it=flt[i];if(it)el.classList.toggle("sel",sel.has(it.path))});const n=sel.size;
  if(n>0&&!lb.classList.contains("open")){$("scnt").textContent=`已选 ${n} 项`;$("sSend").textContent=n>1?`复制 ${n} 项`:"复制到目标";
    $("sTrash").textContent=n>1?`回收站 (${n})`:"回收站 (Del)";$("sPerm").textContent=n>1?`永久删除 (${n})`:"永久删除";$("sRev").style.display=n===1?"inline-flex":"none";$("sbar").classList.add("show")}
  else $("sbar").classList.remove("show")};
const clrSel=()=>{sel.clear();last=-1;updSel()};
const cCtx=()=>{ctx.classList.remove("open");ci=-1};
const clrMt=()=>{vq.length=0;mt.forEach(({el,m})=>{if(m&&m.tagName==="IMG"&&!m.complete&&!m.src.startsWith("blob:"))m.src="";el.remove()});mt.clear()};

async function load(){stb.style.display="flex";stb.textContent="正在扫描目录...";clrMt();gal.style.height="0";
  try{const r=await fetch(`/api/files?recursive=${p.rec?1:0}`),d=await r.json();if(!r.ok)throw new Error(d.error||r.status);
    root=d.rootDir||"";hasP=!!d.hasPillow;hasV=!!d.hasVideoThumb;$("fn").textContent=d.folderName;$("fn").title=root;
    all=d.files.map(x=>{const path=x[0],sl=path.lastIndexOf("/"),name=sl<0?path:path.slice(sl+1),dt=name.lastIndexOf(".");
      return{path,name,ext:dt<0?"":name.slice(dt).toLowerCase(),size:x[1],mtime:x[2],type:x[3],w:x[4],h:x[5],r:0}});
    const ex=[...new Set(all.map(x=>x.ext))].sort(),f=$("flt"),pv=f.value;f.innerHTML="";
    [["all","全部格式"],["image","仅图片"],["video","仅视频"],...ex.map(e=>[e,e.toUpperCase()])].forEach(([v,l])=>{const o=document.createElement("option");o.value=v;o.textContent=l;f.appendChild(o)});
    if([...f.options].some(o=>o.value===pv))f.value=pv;
    applyF();tst(`已加载 ${all.length.toLocaleString()} 项`,"ok")}catch(e){stb.textContent="加载失败："+e.message}}

function applyF(){const q=$("q").value.trim().toLowerCase(),f=$("flt").value;
  flt=(!q&&f==="all")?all.slice():all.filter(x=>(!q||x.path.toLowerCase().includes(q))&&(f==="all"||(f==="image"?x.type===0:f==="video"?x.type===1:x.ext===f)));
  const dr_=p.asc?1:-1;
  if(p.sort==="size")flt.sort((a,b)=>(a.size-b.size)*dr_);
  else if(p.sort==="mtime")flt.sort((a,b)=>(a.mtime-b.mtime)*dr_);
  else if(flt.length<=8000){const co=new Intl.Collator("zh-CN",{numeric:true,sensitivity:"base"});flt.sort((a,b)=>co.compare(a.name,b.name)*dr_)}
  else flt.sort((a,b)=>(a.name<b.name?-1:a.name>b.name?1:0)*dr_);
  last=-1;$("cnt").textContent=flt.length===all.length?`${all.length.toLocaleString()} 项`:`${flt.length.toLocaleString()} / ${all.length.toLocaleString()} 项`;
  clrMt();if(!flt.length){stb.style.display="flex";stb.textContent="无匹配文件";gal.style.height="0";ld=null;updSel();return}
  stb.style.display="none";comp();ren();updSel()}

function comp(){const n=flt.length;if(!n){ld=null;gal.style.height="0";return}
  const W=gal.clientWidth||innerWidth-32,ch=p.cap?CH:0,sz=p.size;
  if(p.layout==="grid"){const cols=Math.max(1,Math.floor((W+GAP)/(sz+GAP))),cw=(W-GAP*(cols-1))/cols,rh=cw+ch+GAP,rows=Math.ceil(n/cols);
    gal.style.height=Math.max(0,rows*rh-GAP)+"px";ld={m:"g",cols,cw,th:cw,rh,rows};return}
  if(p.layout==="justified"){const cs=new Array(n),rows=[];let y=0,s=0;
    while(s<n){let sr=0,e=s;while(e<n){sr+=rat(flt[e]);if(sr*sz+(e-s)*GAP>=W){e++;break}e++}
      const k=e-s,il=e===n,aw=W-(k-1)*GAP,rh=(!il||sr*sz>aw)?aw/sr:sz;let x=0;
      for(let i=s;i<e;i++){const r=rat(flt[i]),w=(il&&rh===sz)?r*rh:(r/sr)*aw;cs[i]={x,y,w,h:rh};x+=w+GAP}
      rows.push({y,b:y+rh+ch,s,e});y+=rh+ch+GAP;s=e}
    gal.style.height=Math.max(0,y-GAP)+"px";ld={m:"j",cs,rows};return}
  const cols=Math.max(1,Math.floor((W+GAP)/(sz+GAP))),cw=(W-GAP*(cols-1))/cols,cy=new Float64Array(cols),ci_=Array.from({length:cols},()=>[]);
  for(let i=0;i<n;i++){let mc=0;for(let c=1;c<cols;c++)if(cy[c]<cy[mc])mc=c;const h=cw/rat(flt[i]),b=cy[mc]+h+ch;ci_[mc].push({i,x:mc*(cw+GAP),y:cy[mc],w:cw,h,b});cy[mc]=b+GAP}
  gal.style.height=Math.max(0,Math.max(...cy)-GAP)+"px";ld={m:"m",ci:ci_}}

function vis(){if(!ld)return[];const rc=gal.getBoundingClientRect(),vt=Math.max(0,-rc.top-OV),vb=Math.max(0,innerHeight-rc.top+OV),o=[];
  if(ld.m==="g"){for(let r=Math.max(0,Math.floor(vt/ld.rh));r<=Math.min(ld.rows-1,Math.floor(vb/ld.rh));r++)for(let c=0;c<ld.cols;c++){const i=r*ld.cols+c;if(i>=flt.length)break;o.push({i,x:c*(ld.cw+GAP),y:r*ld.rh,w:ld.cw,h:ld.th})}return o}
  if(ld.m==="j"){const rs_=ld.rows;let lo=0,hi=rs_.length-1,f=rs_.length;while(lo<=hi){const m=(lo+hi)>>1;if(rs_[m].b>=vt){f=m;hi=m-1}else lo=m+1}
    for(let r=f;r<rs_.length;r++){if(rs_[r].y>vb)break;for(let i=rs_[r].s;i<rs_[r].e;i++){const c=ld.cs[i];o.push({i,x:c.x,y:c.y,w:c.w,h:c.h})}}return o}
  for(const l of ld.ci){let lo=0,hi=l.length-1,f=l.length;while(lo<=hi){const m=(lo+hi)>>1;if(l[m].b>=vt){f=m;hi=m-1}else lo=m+1}
    for(let k=f;k<l.length;k++){if(l[k].y>vb)break;o.push(l[k])}}return o}

function mkCard(i,ps){const it=flt[i],el=document.createElement("div");
  el.className="card"+(sel.has(it.path)?" sel":"")+(cp.has(it.path)?" cp":"");
  el.style.transform=`translate3d(${ps.x}px,${ps.y}px,0)`;el.style.width=ps.w+"px";
  const tw=document.createElement("div");tw.className="tw";tw.style.height=ps.h+"px";
  const info=document.createElement("div");info.className="ci";info.textContent=(it.w>0&&it.h>0)?`${it.w}×${it.h} · ${fb(it.size)}`:`${it.ext.slice(1).toUpperCase()} · ${fb(it.size)}`;
  let m=null;
  if(it.type===1){
    const ph=document.createElement("div");ph.className="vph";ph.textContent="▶";tw.appendChild(ph);
    const put=u=>{if(tw.querySelector("img.vp"))return;const im=document.createElement("img");im.className="vp";im.src=u;im.decoding="async";im.style.cssText="position:absolute;inset:0";
      im.onload=()=>{if(im.naturalWidth&&it.w===0&&it.r===0){const o=rat(it);it.r=im.naturalWidth/im.naturalHeight;if(p.layout!=="grid"&&Math.abs(rat(it)-o)>.08){clearTimeout(dr);dr=setTimeout(srl,300)}}
        if(!tw.querySelector(".vdot")){const d=document.createElement("div");d.className="vdot";d.textContent="▶";tw.appendChild(d)}};
      im.onerror=()=>im.remove();tw.appendChild(im);m=im};
    if(vcache.has(it.path))put(vcache.get(it.path));
    else if(hasV)put(`/vthumb/${ep(it.path)}?v=${it.mtime}`);
    else enqV(it,el,(u,w,h)=>{if(w>0&&h>0&&it.w===0){const o=rat(it);it.w=w;it.h=h;info.textContent=`${w}×${h} · ${fb(it.size)}`;qdim(it,w,h);if(p.layout!=="grid"&&Math.abs(rat(it)-o)>.08){clearTimeout(dr);dr=setTimeout(srl,300)}}if(el.isConnected&&u)put(u)});
    let hv=null;
    el.onmouseenter=()=>{if(hv)return;hv=document.createElement("video");hv.src=murl(it);hv.muted=hv.loop=hv.autoplay=hv.playsInline=true;hv.style.cssText="position:absolute;inset:0;z-index:1";tw.appendChild(hv);hv.play().catch(()=>{})};
    el.onmouseleave=()=>{if(hv){hv.pause();hv.removeAttribute("src");hv.load();hv.remove();hv=null}};
  }else{
    m=document.createElement("img");m.src=turl(it);m.decoding="async";
    m.onload=()=>{if(it.w===0&&m.naturalWidth){const o=rat(it);it.w=m.naturalWidth;it.h=m.naturalHeight;info.textContent=`${it.w}×${it.h} · ${fb(it.size)}`;qdim(it,it.w,it.h);if(p.layout!=="grid"&&Math.abs(rat(it)-o)>.08){clearTimeout(dr);dr=setTimeout(srl,300)}}};
    tw.appendChild(m);
  }
  if(it.type===1||it.ext===".gif"||it.ext===".svg"||it.ext===".webp"){const b=document.createElement("div");b.className="bdg"+(it.type===1?" v":"");b.textContent=it.ext.slice(1);tw.appendChild(b)}
  const cb=document.createElement("button");cb.className="qc";cb.type="button";cb.textContent=cp.has(it.path)?"✓ 已复制":"复制";
  cb.onclick=e=>{e.stopPropagation();cCtx();sendTo([it.path])};cb.ondblclick=e=>e.stopPropagation();tw.appendChild(cb);
  const cap=document.createElement("div");cap.className="cap";const nm=document.createElement("div");nm.className="cn";nm.textContent=it.name;nm.title=it.path;cap.append(nm,info);el.append(tw,cap);
  el.onclick=e=>{e.stopPropagation();cCtx();if(e.shiftKey&&last>=0){if(!e.ctrlKey&&!e.metaKey)sel.clear();for(let k=Math.min(last,i);k<=Math.max(last,i);k++)if(flt[k])sel.add(flt[k].path)}
    else if(e.ctrlKey||e.metaKey){sel.has(it.path)?sel.delete(it.path):sel.add(it.path);last=i}else{sel.clear();sel.add(it.path);last=i}updSel()};
  el.ondblclick=e=>{e.stopPropagation();openLb(i)};
  el.oncontextmenu=e=>{e.preventDefault();e.stopPropagation();if(!sel.has(it.path)){sel.clear();sel.add(it.path);last=i;updSel()}ci=i;
    const n=sel.size;$("cSend").firstChild.textContent=n>1?`复制 ${n} 项到目标文件夹`:"复制到目标文件夹";
    $("cTrash").firstChild.textContent=n>1?`移入回收站 (${n} 项)`:"移入回收站";$("cPerm").firstChild.textContent=n>1?`永久删除 (${n} 项)`:"永久删除（释放空间）";
    $("cRev").style.display=$("cPath").style.display=n===1?"flex":"none";ctx.classList.add("open");
    ctx.style.left=Math.max(8,Math.min(e.clientX,innerWidth-235))+"px";ctx.style.top=Math.max(8,Math.min(e.clientY,innerHeight-230))+"px"};
  return{el,tw,m,cb}}

function ren(){const v=vis(),kp=new Set(),fr=document.createDocumentFragment();
  for(const ps of v){kp.add(ps.i);const ex=mt.get(ps.i);if(ex){ex.el.style.transform=`translate3d(${ps.x}px,${ps.y}px,0)`;ex.el.style.width=ps.w+"px";ex.tw.style.height=ps.h+"px"}
    else{const nd=mkCard(ps.i,ps);mt.set(ps.i,nd);fr.appendChild(nd.el)}}
  mt.forEach((nd,i)=>{if(!kp.has(i)){if(nd.m&&nd.m.tagName==="IMG"&&!nd.m.complete&&!nd.m.src.startsWith("blob:"))nd.m.src="";nd.el.remove();mt.delete(i)}});
  if(fr.childNodes.length)gal.appendChild(fr)}
const ssr=()=>{if(!rs)rs=requestAnimationFrame(()=>{rs=0;ren()})};
const srl=()=>{if(!rl)rl=requestAnimationFrame(()=>{rl=0;comp();ren()})};
const setSz=(v,ns=false)=>{v=Math.max(80,Math.min(560,Math.round(v)));p.size=v;$("sz").value=v;$("szv").textContent=v+"px";if(!ns)save();srl()};

function setTd(v){v=(v||"").trim().replace(/^["']|["']$/g,"");if(v!==p.td){p.td=v;cp.clear();save();updCp()}$("td").value=p.td}
async function pickTd(){try{const r=await fetch("/api/pick_folder",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({initial:$("td").value||p.td})}),d=await r.json();
  if(d.ok&&d.path){setTd(d.path);tst("目标文件夹："+d.path,"ok");return true}if(!d.ok)tst(d.message,"err")}catch(e){tst(e.message,"err")}return false}
async function sendTo(ps){if(!ps.length)return;const iv=$("td").value.trim();if(iv!==p.td)setTd(iv);if(!p.td&&!(await pickTd()))return;
  try{const r=await fetch("/api/copy_to_dir",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({paths:ps,targetDir:p.td})}),d=await r.json();
    (d.donePaths||[]).forEach(x=>cp.add(x));updCp();tst(d.message,d.ok?"ok":"err")}catch(e){tst("复制失败："+e.message,"err")}}
async function copyClip(ps){if(!ps.length)return;try{const r=await fetch("/api/copy_files",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({paths:ps})}),d=await r.json();tst(d.message,d.ok?"ok":"err")}catch(e){tst(e.message,"err")}}
const rev=rp=>fetch("/api/reveal",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({path:rp})}).catch(()=>{});

function askDel(ps,flb,perm){if(!ps.length)return;cCtx();pdel={ps:ps.slice(),flb,perm};const n=ps.length,s=new Set(ps);let tb=0;for(const x of all)if(s.has(x.path))tb+=x.size;
  $("mb").classList.toggle("perm",perm);$("mt").textContent=perm?`⚠ 确认永久删除 ${n} 个文件？`:`确认将 ${n} 个文件移入回收站？`;
  $("md").textContent=(n===1?ps[0]:ps.slice(0,3).join("、")+(n>3?` 等共 ${n} 项`:""))+(perm?`\n预计释放硬盘空间：${fb(tb)}\n\n此操作不可撤销，不会进入回收站！`:`\n总大小：${fb(tb)}\n\n误删可从回收站还原。`);
  $("mYes").className="btn "+(perm?"dn":"wn");$("mYes").disabled=false;$("mYes").textContent=perm?`永久删除 ${n} 项 (Enter)`:`移入回收站 ${n} 项 (Enter)`;mk.classList.add("open")}
const clsMk=()=>{mk.classList.remove("open");pdel=null};
async function execDel(){if(!pdel)return;const {ps,flb,perm}=pdel,pl=lbi;$("mYes").disabled=true;$("mYes").textContent="处理中...";
  [lbs.querySelector("video"),...gal.querySelectorAll("video")].forEach(v=>{if(v){v.pause();v.removeAttribute("src");v.load();v.remove()}});
  await new Promise(r=>setTimeout(r,60));
  try{const r=await fetch("/api/delete_files",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({paths:ps,permanent:perm})}),d=await r.json();clsMk();
    const ds=new Set(d.deletedPaths||[]);if(ds.size){ds.forEach(x=>{sel.delete(x);cp.delete(x);if(vcache.has(x)){URL.revokeObjectURL(vcache.get(x));vcache.delete(x)}});
      all=all.filter(x=>!ds.has(x.path));flt=flt.filter(x=>!ds.has(x.path));last=-1;$("cnt").textContent=`${flt.length.toLocaleString()} 项`;
      clrMt();if(flt.length){comp();ren()}else{stb.style.display="flex";stb.textContent="无文件";gal.style.height="0";ld=null}updCp();updSel();
      if(flb){if(!flt.length)clsLb();else openLb(Math.min(pl,flt.length-1))}}
    tst(d.message,d.ok?"ok":"err")}catch(e){clsMk();tst("删除失败："+e.message,"err")}}

const uTf=()=>{const m=lbs.querySelector("img,video");if(m)m.style.transform=`translate(${lx}px,${ly}px) scale(${sc})`};
function openLb(i){if(i<0||i>=flt.length)return;cCtx();lbi=i;const it=flt[i],old=lbs.querySelector("img,video");
  if(old){if(old.tagName==="VIDEO"){old.pause();old.removeAttribute("src");old.load()}old.remove()}
  const el=document.createElement(it.type===1?"video":"img");el.src=murl(it);
  if(it.type===1){el.controls=el.autoplay=el.loop=true;el.onloadedmetadata=()=>{if(el.videoWidth)$("lbD").textContent=`${el.videoWidth}×${el.videoHeight}`}}
  else{el.draggable=false;el.onload=()=>{if(el.naturalWidth)$("lbD").textContent=`${el.naturalWidth}×${el.naturalHeight}`}}
  lbs.appendChild(el);sc=1;lx=ly=0;uTf();$("lbT").textContent=it.name;$("lbD").textContent=it.w>0?`${it.w}×${it.h}`:"";
  $("lbS").textContent=fb(it.size);$("lbI").textContent=`${i+1} / ${flt.length}`;lb.classList.add("open");updSel()}
const clsLb=()=>{const v=lbs.querySelector("video");if(v){v.pause();v.removeAttribute("src");v.load()}lb.classList.remove("open");lbi=-1;updSel()};

$("bPick").onclick=pickTd;$("td").onchange=()=>setTd($("td").value);
$("bOpen").onclick=()=>fetch("/api/open_dir",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({path:$("td").value||p.td})});
$("sSend").onclick=()=>sendTo([...sel]);$("sCopy").onclick=()=>copyClip([...sel]);$("sRev").onclick=()=>{const f=[...sel][0];if(f)rev(f)};
$("sTrash").onclick=()=>askDel([...sel],false,false);$("sPerm").onclick=()=>askDel([...sel],false,true);$("sClr").onclick=clrSel;
$("cSend").onclick=()=>{sendTo([...sel]);cCtx()};$("cCopy").onclick=()=>{copyClip([...sel]);cCtx()};$("cOpen").onclick=()=>{const i=ci;cCtx();if(i>=0)openLb(i)};
$("cRev").onclick=()=>{const f=[...sel][0];cCtx();if(f)rev(f)};$("cPath").onclick=async()=>{const f=[...sel][0];cCtx();if(f){try{await navigator.clipboard.writeText(fpath(f));tst("已复制路径","ok")}catch{}}};
$("cTrash").onclick=()=>askDel([...sel],false,false);$("cPerm").onclick=()=>askDel([...sel],false,true);
$("lbX").onclick=clsLb;$("lbP").onclick=e=>{e.stopPropagation();openLb((lbi-1+flt.length)%flt.length)};$("lbN").onclick=e=>{e.stopPropagation();openLb((lbi+1)%flt.length)};
$("lSend").onclick=()=>{if(flt[lbi])sendTo([flt[lbi].path])};$("lCopy").onclick=()=>{if(flt[lbi])copyClip([flt[lbi].path])};
$("lRev").onclick=()=>{if(flt[lbi])rev(flt[lbi].path)};$("lTrash").onclick=()=>{if(flt[lbi])askDel([flt[lbi].path],true,false)};$("lPerm").onclick=()=>{if(flt[lbi])askDel([flt[lbi].path],true,true)};
$("mNo").onclick=clsMk;$("mYes").onclick=execDel;mk.onclick=e=>{if(e.target===mk)clsMk()};
lbs.onclick=e=>{if(e.target===lbs)clsLb()};lbs.ondblclick=e=>{if(e.target.tagName==="IMG"){sc=sc>1?1:2;lx=ly=0;uTf()}};
lbs.addEventListener("wheel",e=>{if(e.target.tagName==="VIDEO")return;e.preventDefault();sc=Math.max(.25,Math.min(8,sc*(e.deltaY<0?1.15:1/1.15)));uTf()},{passive:false});
lbs.onmousedown=e=>{if(e.target.tagName!=="IMG")return;drag=true;dx=e.clientX-lx;dy=e.clientY-ly};
window.onmousemove=e=>{if(!drag)return;lx=e.clientX-dx;ly=e.clientY-dy;uTf()};window.onmouseup=()=>{drag=false};
window.addEventListener("keydown",e=>{
  if(mk.classList.contains("open")){if(e.key==="Escape")clsMk();else if(e.key==="Enter"&&!$("mYes").disabled)execDel();return}
  if(["INPUT","TEXTAREA","SELECT"].includes(e.target?.tagName))return;
  if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==="c"&&!(window.getSelection()+"").length){
    if(lb.classList.contains("open")&&flt[lbi]){e.preventDefault();copyClip([flt[lbi].path])}else if(sel.size){e.preventDefault();copyClip([...sel])}return}
  if(e.key==="Delete"){if(lb.classList.contains("open")&&flt[lbi]){e.preventDefault();askDel([flt[lbi].path],true,e.shiftKey)}else if(sel.size){e.preventDefault();askDel([...sel],false,e.shiftKey)}return}
  if(e.key==="Escape"){if(lb.classList.contains("open"))clsLb();else if(ctx.classList.contains("open"))cCtx();else clrSel();return}
  if(lb.classList.contains("open")){if(e.key==="ArrowLeft")openLb((lbi-1+flt.length)%flt.length);else if(e.key==="ArrowRight")openLb((lbi+1)%flt.length)}
});
window.onclick=e=>{cCtx();if(e.target===document.body||e.target===gal||e.target.classList.contains("main"))clrSel()};
window.addEventListener("wheel",e=>{if(e.ctrlKey&&!lb.classList.contains("open")){e.preventDefault();setSz(p.size+(e.deltaY<0?20:-20))}},{passive:false});
window.addEventListener("scroll",()=>{cCtx();ssr()},{passive:true});window.onresize=()=>{cCtx();clearTimeout(dr);dr=setTimeout(srl,80)};
$("sz").oninput=e=>setSz(+e.target.value,true);$("sz").onchange=save;$("zmOut").onclick=()=>setSz(p.size-30);$("zmIn").onclick=()=>setSz(p.size+30);
let qt=0;$("q").oninput=()=>{clearTimeout(qt);qt=setTimeout(applyF,180)};$("flt").onchange=applyF;
$("srt").onchange=()=>{p.sort=$("srt").value;save();applyF()};$("sdir").onclick=()=>{p.asc=!p.asc;save();syncUI();applyF()};
$("thm").onchange=()=>{p.thm=$("thm").value;save();syncUI()};
$("bRec").onclick=()=>{p.rec=!p.rec;save();syncUI();load()};$("bCap").onclick=()=>{p.cap=!p.cap;save();syncUI();srl()};
$("bChk").onclick=()=>{p.chk=!p.chk;save();syncUI()};$("bRef").onclick=load;
document.querySelectorAll(".seg button").forEach(b=>b.onclick=()=>{p.layout=b.dataset.l;save();syncUI();srl()});

// __MEM_UI__
let memReady = false, memLast = "", memBm = "", memTimer = 0;

function memBuild() {
  return {
    prefs: Object.assign({}, p),
    lastPath: memLast,
    bookmark: memBm,
    copied: [...cp].slice(-5000),
    updatedAt: Math.floor(Date.now() / 1000)
  };
}
function memSave(now = false) {
  if (!memReady) return;
  clearTimeout(memTimer);
  const run = () => {
    const body = JSON.stringify(memBuild());
    fetch("/api/state", { method: "POST", headers: { "Content-Type": "application/json" }, body }).catch(() => {});
  };
  if (now) run();
  else memTimer = setTimeout(run, 600);
}
function memBeacon() {
  if (!memReady) return;
  const blob = new Blob([JSON.stringify(memBuild())], { type: "application/json" });
  try { navigator.sendBeacon("/api/state", blob); } catch {}
}
function paintBm() {
  mt.forEach(({ el, tw }, i) => {
    const it = flt[i];
    if (!it) return;
    const isBm = !!memBm && it.path === memBm;
    el.classList.toggle("bmk", isBm);
    let tag = tw.querySelector(".bmk-tag");
    if (isBm && !tag) {
      tag = document.createElement("div");
      tag.className = "bmk-tag";
      tag.textContent = "书签";
      tw.appendChild(tag);
    } else if (!isBm && tag) {
      tag.remove();
    }
  });
  const bb = $("bJumpBm");
  if (bb) bb.style.display = memBm ? "inline-flex" : "none";
}
function getItemY(idx) {
  if (!ld || idx < 0) return -1;
  if (ld.m === "g") return Math.floor(idx / ld.cols) * ld.rh;
  if (ld.m === "j") return ld.cs[idx] ? ld.cs[idx].y : -1;
  for (const col of ld.ci) {
    for (const o of col) if (o.i === idx) return o.y;
  }
  return -1;
}
function jumpToPath(targetPath, label) {
  if (!targetPath || !flt.length) return false;
  const idx = flt.findIndex(x => x.path === targetPath);
  if (idx < 0) { if (label) tst("当前筛选下找不到：" + targetPath, "err"); return false; }
  const y = getItemY(idx);
  if (y < 0) return false;
  const top = gal.getBoundingClientRect().top + scrollY + y - 130;
  window.scrollTo({ top: Math.max(0, top), behavior: "instant" });
  requestAnimationFrame(() => {
    ren();
    paintBm();
    const nd = mt.get(idx);
    if (nd) {
      nd.el.classList.add("flash");
      setTimeout(() => nd.el.classList.remove("flash"), 1400);
    }
  });
  if (label) tst(label + "：" + flt[idx].name, "ok");
  return true;
}
function trackTopItem() {
  if (!memReady || !flt.length || !ld) return;
  const rc = gal.getBoundingClientRect();
  const curTop = Math.max(0, -rc.top);
  const vs = vis();
  let best = null, bestD = 1e9;
  for (const o of vs) {
    const d = Math.abs(o.y - curTop);
    if (d < bestD) { bestD = d; best = o; }
  }
  if (best && flt[best.i]) {
    const np = flt[best.i].path;
    if (np !== memLast) { memLast = np; memSave(false); }
  }
}

// 顶部栏加「跳到上次」「跳到书签」按钮
const tbar = document.querySelector(".tbar");
const tstat = $("tstat");
const bJumpLast = document.createElement("button");
bJumpLast.className = "btn sm"; bJumpLast.textContent = "跳到上次";
bJumpLast.onclick = () => { if (memLast) jumpToPath(memLast, "已跳到上次"); else tst("还没有浏览记录"); };
const bJumpBm = document.createElement("button");
bJumpBm.id = "bJumpBm"; bJumpBm.className = "btn sm bmkb"; bJumpBm.textContent = "跳到书签";
bJumpBm.style.display = "none";
bJumpBm.onclick = () => jumpToPath(memBm, "已跳到书签");
tbar.insertBefore(bJumpLast, tstat);
tbar.insertBefore(bJumpBm, tstat);

// 右键菜单加「设为/取消书签」
const cSep = document.createElement("div"); cSep.className = "sep"; ctx.appendChild(cSep);
const cBm = document.createElement("div"); cBm.className = "ci2 w";
cBm.innerHTML = "<span>设为书签标记</span><span>记忆</span>";
cBm.onclick = () => {
  const first = [...sel][0];
  cCtx();
  if (!first) return;
  if (memBm === first) { memBm = ""; tst("已取消书签"); }
  else { memBm = first; tst("已设为书签（下次可一键跳转）", "ok"); }
  paintBm();
  memSave(true);
};
ctx.appendChild(cBm);

window.addEventListener("scroll", () => {
  requestAnimationFrame(paintBm);
  trackTopItem();
}, { passive: true });
window.addEventListener("beforeunload", memBeacon);
window.addEventListener("pagehide", memBeacon);

// 监听设置与复制变化自动存记忆文件
const _origSave = save;
let _saveHook = () => {};
["sz","srt","sdir","thm","bRec","bCap","bChk","td"].forEach(id => {
  const el = $(id);
  if (el) el.addEventListener("change", () => memSave(false));
});
document.querySelectorAll(".seg button").forEach(b => b.addEventListener("click", () => setTimeout(() => memSave(false), 50)));
window.addEventListener("click", () => setTimeout(() => { if (memReady) paintBm(); }, 40));

// 启动时先读记忆文件 -> 恢复查看方式 -> 加载目录 -> 跳回上次/书签位置
(async () => {
  try {
    const r = await fetch("/api/state");
    const st = await r.json();
    if (st && typeof st === "object") {
      if (st.prefs && typeof st.prefs === "object") Object.assign(p, st.prefs);
      if (Array.isArray(st.copied)) st.copied.forEach(x => cp.add(x));
      if (typeof st.lastPath === "string") memLast = st.lastPath;
      if (typeof st.bookmark === "string") memBm = st.bookmark;
    }
  } catch {}
  syncUI();
  await load();
  memReady = true;
  paintBm();
  const jumpTarget = memBm || memLast;
  if (jumpTarget) {
    setTimeout(() => jumpToPath(jumpTarget, memBm ? "已回到书签位置" : "已回到上次位置"), 80);
  }
})();

})();</script></body></html>"""

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): return
    def _abs(self, rel):
        ap = os.path.realpath(os.path.join(ROOT_DIR, rel))
        try: return ap if os.path.commonpath([ROOT_DIR, ap]) == ROOT_DIR and os.path.isfile(ap) else None
        except ValueError: return None
    def _json(self, obj, st=200):
        b = json.dumps(obj, ensure_ascii=False, separators=(",",":")).encode("utf-8")
        self.send_response(st); self.send_header("Content-Type","application/json;charset=utf-8")
        self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
    def _body(self):
        return json.loads(self.rfile.read(min(int(self.headers.get("Content-Length","0")), 4*1024*1024)).decode("utf-8"))
    def do_POST(self):
        pt = urlsplit(self.path).path
        try:
            d = self._body()
            if pt == "/api/delete_files":
                perm = bool(d.get("permanent", False)); m, aps = {}, []
                for rp in d.get("paths", []):
                    ap = self._abs(str(rp))
                    if ap: n = os.path.normpath(ap); aps.append(n); m[n] = str(rp)
                if perm:
                    da, fa, freed, err = perm_delete(aps)
                    rels = [m[x] for x in da if x in m]; del_dims(rels)
                    msg = f"已永久删除 {len(rels)} 个文件，释放 {fmt_bytes(freed)}" + (f"（{len(fa)} 失败: {err[:50]}）" if fa else "")
                else:
                    da, fa, err = trash_files(aps)
                    rels = [m[x] for x in da if x in m]; del_dims(rels)
                    msg = f"已移入回收站 {len(rels)} 个文件" + (f"（{len(fa)} 失败: {err[:50]}）" if fa else "")
                return self._json({"ok": bool(rels) and not fa, "deletedPaths": rels, "message": msg})
            if pt == "/api/pick_folder":
                ok, res = pick_folder(str(d.get("initial","")))
                return self._json({"ok": ok, "path": res if ok else "", "message": "" if ok else res})
            if pt == "/api/copy_to_dir":
                m, aps = {}, []
                for rp in d.get("paths", []):
                    ap = self._abs(str(rp))
                    if ap: aps.append(ap); m[ap] = str(rp)
                res = copy_to_dir(aps, str(d.get("targetDir","")))
                res["donePaths"] = [m[x] for x in res.pop("done",[]) if x in m]
                return self._json(res)
            if pt == "/api/open_dir":
                td = os.path.normpath(str(d.get("path","")).strip().strip('"'))
                if os.path.isdir(td):
                    subprocess.Popen(f'explorer "{td}"' if os.name=="nt" else (["open",td] if sys.platform=="darwin" else ["xdg-open",td]))
                    return self._json({"ok": True})
                return self._json({"ok": False, "message": "目标不存在"})
            if pt == "/api/copy_files":
                ok, msg = copy_to_clip([ap for rp in d.get("paths",[]) if (ap := self._abs(str(rp)))])
                return self._json({"ok": ok, "message": msg})
            if pt == "/api/reveal":
                ap = self._abs(str(d.get("path","")))
                if not ap: return self._json({"ok": False}, 404)
                np = os.path.normpath(ap)
                subprocess.Popen(f'explorer /select,"{np}"' if os.name=="nt" else (["open","-R",np] if sys.platform=="darwin" else ["xdg-open",os.path.dirname(np)]))
                return self._json({"ok": True})
            if pt == "/api/state":
                return self._json({"ok": save_state(d)})
            if pt == "/api/dims":
                save_dims([(str(r[0]),int(r[1]),int(r[2]),int(r[3]),int(r[4])) for r in d if isinstance(r,list) and len(r)==5])
                return self._json({"ok": True})
        except Exception as e:
            traceback.print_exc(); return self._json({"ok": False, "message": str(e)}, 500)
        self.send_error(404)
    def do_GET(self):
        pr = urlsplit(self.path); rt = pr.path
        if rt == "/":
            b = HTML.encode("utf-8"); self.send_response(200); self.send_header("Content-Type","text/html;charset=utf-8")
            self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b); return
        if rt == "/api/state": return self._json(load_state())
        if rt == "/api/files":
            rec = parse_qs(pr.query).get("recursive",["0"])[0] == "1"
            return self._json({"rootDir":ROOT_DIR,"folderName":os.path.basename(ROOT_DIR) or ROOT_DIR,"hasPillow":HAS_PILLOW,"hasVideoThumb":HAS_VTHUMB,"files":scan_media(ROOT_DIR,rec)})
        if rt.startswith("/vthumb/"):
            rel = unquote(rt[8:]); ap = self._abs(rel)
            tp = make_vid_thumb(ap, rel, 400) if ap else None
            return self._serve(tp, "image/jpeg", 86400) if tp else self.send_error(404)
        if rt.startswith("/thumb/"):
            rel = unquote(rt[7:]); ap = self._abs(rel)
            if not ap: return self.send_error(404)
            try: bk = 640 if int(parse_qs(pr.query).get("s",["360"])[0]) >= 500 else 360
            except ValueError: bk = 360
            tp, mi = make_img_thumb(ap, rel, os.path.splitext(ap)[1].lower(), bk)
            return self._serve(tp, mi, 86400) if tp else self._serve(ap, None, 3600)
        if rt.startswith("/media/"):
            ap = self._abs(unquote(rt[7:]))
            return self._serve(ap, None, 3600) if ap else self.send_error(404)
        self.send_error(404)
    def _serve(self, path, ctype=None, cache=3600):
        sz = os.path.getsize(path); ct = ctype or mimetypes.guess_type(path)[0] or "application/octet-stream"
        s, e, st = 0, sz - 1, 200; rg = self.headers.get("Range")
        if rg:
            m = re.match(r"bytes=(\d*)-(\d*)", rg)
            if m:
                if m.group(1): s = int(m.group(1))
                if m.group(2): e = min(int(m.group(2)), sz - 1)
                if s >= sz or s > e:
                    self.send_response(416); self.send_header("Content-Range", f"bytes */{sz}"); self.end_headers(); return
                st = 206
        ln = e - s + 1
        self.send_response(st); self.send_header("Content-Type", ct); self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(ln)); self.send_header("Cache-Control", f"public, max-age={cache}")
        if st == 206: self.send_header("Content-Range", f"bytes {s}-{e}/{sz}")
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(s); rem = ln
                while rem > 0:
                    ch = f.read(min(65536, rem))
                    if not ch: break
                    self.wfile.write(ch); rem -= len(ch)
        except (BrokenPipeError, ConnectionResetError): pass

def main():
    global ROOT_DIR, DIR_HASH, CACHE_ROOT, THUMB_DIR, DB_PATH
    if len(sys.argv) <= 1 and getattr(sys, "frozen", False):
        _ok, _picked = pick_folder(os.path.expanduser("~"))
        if not _ok or not _picked or not os.path.isdir(_picked):
            return
        ROOT_DIR = os.path.realpath(_picked)
        DIR_HASH = hashlib.md5(ROOT_DIR.encode("utf-8")).hexdigest()[:12]
        CACHE_ROOT = os.path.join(tempfile.gettempdir(), f"eagle_viewer_cache_{DIR_HASH}")
        THUMB_DIR = os.path.join(CACHE_ROOT, "thumbs")
        DB_PATH = os.path.join(CACHE_ROOT, "meta.db")
        os.makedirs(THUMB_DIR, exist_ok=True)
    init_db()
    pref_port = 18000 + (int(DIR_HASH[:4], 16) % 20000)
    try: srv = ThreadingHTTPServer(("127.0.0.1", pref_port), Handler)
    except OSError: srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print(f"已启动: {url}\n目录: {ROOT_DIR}\nPillow: {HAS_PILLOW} | 视频缓存: {'ffmpeg' if FFMPEG_BIN else ('OpenCV' if HAS_CV2 else '浏览器截帧')}", flush=True)
    webbrowser.open(url)
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
    finally: srv.server_close()

if __name__ == "__main__":
    main()