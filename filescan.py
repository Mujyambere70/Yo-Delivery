"""
filescan.py - version 1.10: a safety check of every file people upload (help-desk files, pictures, CSV).

Built in (always):
  * the file must really be what its name and type say (the first bytes of a JPEG, PNG or PDF)
  * the EICAR test file of the antivirus industry is caught (so the check itself can be tested safely)
  * programs and scripts are refused: Windows .exe/.dll (MZ), Linux ELF, Mac Mach-O, shell scripts, HTML / SVG with
    script, Office macros (vbaProject), and ZIP archives hidden inside a picture
  * PDF files with JavaScript, automatic actions or embedded files are refused
With CLAMAV_HOST (and CLAMAV_PORT, default 3310) the file is also sent to a ClamAV server (clamd, INSTREAM command),
which knows millions of real virus signatures. If ClamAV does not answer, the built-in result is kept and the
answer says so.
"""

import re
import socket
import struct

EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
MAGIC = {"image/jpeg": (b"\xff\xd8\xff",), "image/png": (b"\x89PNG\r\n\x1a\n",), "application/pdf": (b"%PDF-",),
         "text/csv": (), "image/webp": (b"RIFF",)}
PROGRAMS = ((b"MZ", "a Windows program"), (b"\x7fELF", "a Linux program"), (b"\xcf\xfa\xed\xfe", "a Mac program"),
            (b"\xca\xfe\xba\xbe", "a Mac or Java program"), (b"#!", "a script"))
PDF_DANGER = re.compile(rb"/(JavaScript|JS|Launch|OpenAction|AA|EmbeddedFile|RichMedia|XFA)\b")
SCRIPT = re.compile(rb"<\s*script|javascript:|on(load|error|click)\s*=", re.I)


def builtin_scan(blob, mime):
    """(ok, reason). Reason is "" when ok."""
    head = blob[:16]
    if EICAR in blob[:4096]:
        return False, "The file contains the EICAR test virus."
    for magic, what in PROGRAMS:
        if head.startswith(magic):
            return False, f"The file is {what}, not a document or a picture."
    want = MAGIC.get(mime)
    if want is None:
        return False, "This type of file is not accepted."
    if want and not any(head.startswith(m) for m in want):
        return False, "The file is not really the type its name says."
    if mime == "application/pdf" and PDF_DANGER.search(blob):
        return False, "The PDF contains JavaScript, an automatic action or a hidden file."
    hidden_zip = b"PK\x03\x04" in blob[64:] and b"PK\x05\x06" in blob[64:]      # a whole archive glued to the picture
    if mime.startswith("image/") and (hidden_zip or b"vbaProject" in blob):
        return False, "The picture hides an archive or a macro."
    if mime == "text/csv" and (b"\x00" in blob or SCRIPT.search(blob[:200000])):
        return False, "The CSV file contains program code."
    if mime in ("image/svg+xml", "text/html") or SCRIPT.search(blob[:2048]) and not mime.startswith("image/"):
        return False, "The file contains a script."
    return True, ""


def clamd_scan(blob, host, port=3310, timeout=8, connect=None):
    """Ask a ClamAV daemon (INSTREAM). Returns (ok, reason) or None when it cannot be reached."""
    try:
        s = (connect or socket.create_connection)((host, int(port)), timeout)
    except OSError:
        return None
    try:
        s.sendall(b"zINSTREAM\0")
        for i in range(0, len(blob), 8192):
            chunk = blob[i:i + 8192]
            s.sendall(struct.pack(">I", len(chunk)) + chunk)
        s.sendall(struct.pack(">I", 0))
        answer = b""
        while not answer.endswith(b"\0"):
            part = s.recv(4096)
            if not part:
                break
            answer += part
    except OSError:
        return None
    finally:
        try:
            s.close()
        except OSError:
            pass
    text = answer.rstrip(b"\0").decode("utf-8", "replace")
    if text.endswith("OK"):
        return True, ""
    if "FOUND" in text:
        return False, "Virus found: " + text.split(":", 1)[-1].replace("FOUND", "").strip()
    return None


def scan(blob, mime, env=None, connect=None):
    """{"ok", "reason", "engine"} - engine is "built-in" or "built-in + ClamAV" (or a note that ClamAV was away)."""
    ok, reason = builtin_scan(blob, mime)
    engine = "built-in"
    host = (env or {}).get("CLAMAV_HOST", "")
    if ok and host:
        res = clamd_scan(blob, host, (env or {}).get("CLAMAV_PORT", 3310), connect=connect)
        if res is None:
            engine = "built-in (ClamAV did not answer)"
        else:
            ok, reason = res
            engine = "built-in + ClamAV"
    return {"ok": ok, "reason": reason, "engine": engine}


def sniff(blob, filename=""):
    """The real type of a file from its first bytes (the name only decides between text types)."""
    head = blob[:16]
    for mime, magics in MAGIC.items():
        if magics and any(head.startswith(m) for m in magics):
            return mime
    name = str(filename or "").lower()
    if name.endswith(".csv") or name.endswith(".txt"):
        return "text/csv"
    return ""


def scan_upload(blob, filename="", env=None, connect=None):
    """For any uploaded file (the type is found from the bytes). Unknown types are only checked for programs and
    the test virus here; the page that takes the file still decides which types it accepts."""
    mime = sniff(blob, filename)
    if mime:
        return dict(scan(blob, mime, env, connect), mime=mime)
    if EICAR in blob[:4096]:
        return {"ok": False, "reason": "The file contains the EICAR test virus.", "engine": "built-in", "mime": ""}
    for magic, what in PROGRAMS:
        if blob[:16].startswith(magic):
            return {"ok": False, "reason": f"The file is {what}, not a document or a picture.", "engine": "built-in",
                    "mime": ""}
    return {"ok": True, "reason": "", "engine": "built-in", "mime": ""}
