"""Print one color page over IPP, so the ink doesn't dry in the print heads.

Fails (and so alerts) if the printer is unreachable, has a fault, or doesn't finish the page.
With --check it asks the printer whether it would accept the page, but prints nothing.
"""

import os
import struct
import sys
import time
import urllib.request

HOST = os.environ["PRINTER_HOST"]
PAGE = os.environ["PAGE"]
WAIT = int(os.environ.get("WAIT_SECONDS", "1800"))
URI = f"ipp://{HOST}/ipp/print"

PRINT_JOB, VALIDATE_JOB, GET_JOB, GET_PRINTER = 0x02, 0x04, 0x09, 0x0B
CHARSET, LANGUAGE, URI_TAG, NAME, MIME, KEYWORD, INTEGER, ENUM = 0x47, 0x48, 0x45, 0x42, 0x49, 0x44, 0x21, 0x23
STOPPED = 5
JOB_DONE = {7: "canceled", 8: "aborted", 9: "completed"}


def attr(tag, name, value):
    if isinstance(value, int):
        value = struct.pack(">i", value)
    else:
        value = value.encode()
    name = name.encode()
    return struct.pack(">BH", tag, len(name)) + name + struct.pack(">H", len(value)) + value


def request(operation, attributes=(), job_attributes=(), data=b""):
    body = struct.pack(">BBHI", 2, 0, operation, 1) + b"\x01"
    body += attr(CHARSET, "attributes-charset", "utf-8")
    body += attr(LANGUAGE, "attributes-natural-language", "en")
    body += attr(URI_TAG, "printer-uri", URI)
    body += b"".join(attr(*a) for a in attributes)
    if job_attributes:
        body += b"\x02" + b"".join(attr(*a) for a in job_attributes)
    body += b"\x03" + data
    http = urllib.request.Request(
        f"http://{HOST}:631/ipp/print", body, {"Content-Type": "application/ipp"}
    )
    with urllib.request.urlopen(http, timeout=60) as response:
        return parse(response.read())


def parse(raw):
    status = struct.unpack(">H", raw[2:4])[0]
    found, name, i = {}, None, 8
    while i < len(raw) and raw[i] != 0x03:
        tag = raw[i]
        i += 1
        if tag < 0x10:  # start of a new group
            continue
        size = struct.unpack(">H", raw[i : i + 2])[0]
        name = raw[i + 2 : i + 2 + size].decode() if size else name
        i += 2 + size
        size = struct.unpack(">H", raw[i : i + 2])[0]
        value = raw[i + 2 : i + 2 + size]
        i += 2 + size
        if tag in (INTEGER, ENUM):
            value = struct.unpack(">i", value)[0]
        else:
            value = value.decode(errors="replace")
        found.setdefault(name, []).append(value)
    if status >= 0x0100:
        raise RuntimeError(f"printer refused the request: status {status:#06x}")
    return found


def fault():
    """Why the printer can't print right now, or None."""
    try:
        printer = request(GET_PRINTER)
    except OSError as error:
        return f"unreachable: {error}"
    reasons = printer.get("printer-state-reasons", [])
    print("printer state", printer["printer-state"][0], "reasons", reasons, flush=True)
    bad = [r for r in reasons if r.endswith("-error") or r.startswith("marker-supply-empty")]
    if printer["printer-state"][0] == STOPPED or bad:
        return f"stopped or faulty: {reasons}"
    return None


def main():
    check = "--check" in sys.argv
    deadline = time.monotonic() + (0 if check else WAIT)
    # Nothing has been sent yet, so waiting and retrying can't print twice
    while problem := fault():
        if time.monotonic() >= deadline:
            sys.exit(f"printer {problem}")
        print(f"printer {problem}, trying again in a minute", flush=True)
        time.sleep(60)

    with open(PAGE, "rb") as file:
        page = file.read()
    operation = [
        (NAME, "requesting-user-name", "printer-ink"),
        (NAME, "job-name", "Weekly ink check"),
        (MIME, "document-format", "image/jpeg"),
    ]
    settings = [
        (INTEGER, "copies", 1),
        (KEYWORD, "sides", "one-sided"),
        (KEYWORD, "media", "na_letter_8.5x11in"),
        (ENUM, "print-quality", 4),  # normal; the printer defaults to draft, which uses less ink
        (KEYWORD, "print-color-mode", "color"),
    ]
    if check:
        request(VALIDATE_JOB, operation, settings)
        print("the printer would accept this page; nothing was printed")
        return

    job = request(PRINT_JOB, operation, settings, page)["job-id"][0]
    print("sent as job", job, flush=True)
    deadline = time.monotonic() + WAIT
    state, reasons = None, []
    while time.monotonic() < deadline:
        time.sleep(10)
        try:
            status = request(GET_JOB, [(INTEGER, "job-id", job)])
        except OSError as error:
            print("couldn't check the job:", error, flush=True)
            continue
        state, reasons = status["job-state"][0], status.get("job-state-reasons", [])
        if state in JOB_DONE:
            break
    print("job", JOB_DONE.get(state, f"still in state {state}"), reasons)
    if JOB_DONE.get(state) != "completed":
        sys.exit("the page didn't finish printing")


main()
