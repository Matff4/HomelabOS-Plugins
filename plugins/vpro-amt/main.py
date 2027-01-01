"""Direct Intel AMT over pinned TLS. Only operator-provisioned destinations."""
import asyncio
import base64
import hashlib
import http.client
import re
import secrets
import socket
import ssl
import struct
import threading
import time
import uuid
from urllib.request import parse_http_list, parse_keqv_list
from xml.etree import ElementTree as ET

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from typing import Literal

from core.console import console

router = APIRouter()
local = [Depends(console)]
CIM = "http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/"
WS = "http://schemas.dmtf.org/wbem/wsman/1/wsman.xsd"
ADDR = "http://schemas.xmlsoap.org/ws/2004/08/addressing"
POWER = {"on": 2, "off": 8, "reset": 10, "cycle": 5}
AMT = "http://intel.com/wbem/wscim/1/amt-schema/1/"
TRANSFER = "http://schemas.xmlsoap.org/ws/2004/09/transfer/"
power_lock = threading.Lock()
pending = {}
connections = set()
busy = set()
drives = set()
operations = {}


def setup(services):
    global store
    store = services["@credentials"]

    def close():
        for task in list(connections):
            task.cancel()
    return close


def target(slot):
    host = (store.read() or {}).get(slot)
    if not host or not re.fullmatch(r"[a-z0-9-]{1,32}", slot):
        raise HTTPException(400, "Unknown AMT host.")
    return host


class ProtocolError(Exception):
    pass


def tls():
    # The firmware uses self-signed certificates. Check the provisioned SHA-256
    # fingerprint on every socket before sending any application bytes.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
    return ctx


def verify(sock, host):
    actual = hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()
    if not secrets.compare_digest(actual, host["fingerprint"]):
        raise ProtocolError("AMT certificate changed. Verify its fingerprint locally.")


def digest(host, realm, nonce, uri, cnonce):
    # Intel AMT Digest with qop=auth inside the pinned TLS connection.
    def md5(s):
        return hashlib.md5(s.encode(), usedforsecurity=False).hexdigest()
    user = md5(host["user"] + ":" + realm + ":" + host["password"])
    method = md5("POST:" + uri)
    return md5(f"{user}:{nonce}:00000001:{cnonce}:auth:{method}")


def authorization(host, challenge):
    if not challenge.lower().startswith("digest "):
        raise ProtocolError("AMT did not offer Digest authentication.")
    data = parse_keqv_list(parse_http_list(challenge[7:]))
    if data.get("algorithm", "MD5").upper() != "MD5" or "auth" not in data.get("qop", "").split(","):
        raise ProtocolError("Unsupported AMT authentication mode.")
    realm, nonce = data["realm"], data["nonce"]
    cnonce = secrets.token_hex(16)
    values = dict(username=host["user"], realm=realm, nonce=nonce, uri="/wsman",
                  cnonce=cnonce, response=digest(host, realm, nonce, "/wsman", cnonce))
    if "opaque" in data:
        values["opaque"] = data["opaque"]
    if any(re.search(r'["\\\r\n]', value) for value in values.values()):
        raise ProtocolError("Invalid AMT authentication challenge.")
    return "Digest " + ", ".join(f'{k}="{v}"' for k,v in values.items()) + ", qop=auth, nc=00000001"


def soap(host, resource, action, body=""):
    namespace = AMT if resource.startswith("AMT_") else CIM
    xml = f"""<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:a="{ADDR}" xmlns:w="{WS}">
<s:Header><a:To>/wsman</a:To><w:ResourceURI>{namespace}{resource}</w:ResourceURI>
<a:ReplyTo><a:Address>{ADDR}/role/anonymous</a:Address></a:ReplyTo>
<a:Action>{action}</a:Action><a:MessageID>uuid:{uuid.uuid4()}</a:MessageID><w:OperationTimeout>PT60S</w:OperationTimeout></s:Header>
<s:Body>{body}</s:Body></s:Envelope>""".encode()
    headers = {"Content-Type": "application/soap+xml;charset=UTF-8"}
    conn = http.client.HTTPSConnection(host["ip"], 16993, timeout=7, context=tls())
    try:
        # Keep the challenge and authenticated request on the same connection.
        conn.auto_open = False
        for attempt in range(2):
            if conn.sock is None:
                conn.connect()
                verify(conn.sock, host)
            conn.request("POST", "/wsman", xml, headers)
            res = conn.getresponse()
            raw = res.read(262145)
            if len(raw) > 262144:
                raise ProtocolError("Oversized AMT reply.")
            if res.status == 401 and attempt == 0:
                headers["Authorization"] = authorization(host, res.getheader("WWW-Authenticate", ""))
                continue
            if res.status != 200:
                operation = action.rsplit("/", 1)[-1]
                detail = "Check credentials and WS-Man access." if res.status in (401,403) else "Firmware rejected the request."
                try:
                    fault = ET.fromstring(raw)
                    reason = field(fault, "Text") or ""
                    if reason and len(reason)<=160 and re.fullmatch(r"[\w .,():/-]+",reason):
                        detail = reason
                except ET.ParseError:
                    pass
                raise ProtocolError(f"{resource} {operation} HTTP {res.status}. {detail}")
            return ET.fromstring(raw)
    finally:
        conn.close()


def field(tree, key):
    return tree.findtext(".//{*}"+key)


def firmware_event(host):
    """Return one timestamped POST event, never the controller's full log."""
    uri = AMT+"AMT_MessageLog"
    body = f"""<p:GetRecords_INPUT xmlns:p="{uri}">
<p:IterationIdentifier>1</p:IterationIdentifier><p:MaxReadRecords>32</p:MaxReadRecords>
</p:GetRecords_INPUT>"""
    tree = soap(host,"AMT_MessageLog",uri+"/GetRecords",body)
    if field(tree,"ReturnValue") != "0":
        return {}
    stages = {5:"UEFI setup", 6:"USB initialization", 7:"PCI initialization",
              9:"Video initialization", 19:"OS boot started"}
    for item in tree.findall(".//{*}RecordArray"):
        try:
            data = base64.b64decode(item.text or "",validate=True)
        except ValueError:
            continue
        # Intel AMT log records, newest first. Sensor 0Fh, event data byte 2.
        if len(data)<15 or data[5:7]!=b"\x0f\x6f" or data[13]==235:
            continue
        kind = {0:"POST error", 1:"POST hang", 2:stages.get(data[14],"Firmware startup")}.get(data[7])
        timestamp = int.from_bytes(data[:4],"little")
        if kind and timestamp not in (0,0xffffffff):
            return {"event":kind,"timestamp":timestamp}
    return {}


def status_of(host):
    tree = soap(host, "CIM_AssociatedPowerManagementService",
                "http://schemas.xmlsoap.org/ws/2004/09/transfer/Get")
    code = field(tree, "PowerState")
    if not code:
        raise ProtocolError("Power state missing from AMT reply.")
    available = [e.text for e in tree.findall(".//{*}AvailableRequestedPowerStates")]
    return {"state": code, "available": available, "power": {"2":"On", "3":"Standby", "4":"Sleep", "7":"Hibernate",
            "8":"Soft off", "9":"Power cycle", "10":"Reset"}.get(code, "State "+code)}


def setup_boot(host):
    caps = soap(host, "AMT_BootCapabilities", TRANSFER+"Get")
    if field(caps, "BIOSSetup") != "true":
        raise ProtocolError("AMT does not advertise firmware setup.")
    resource = "AMT_BootSettingData"
    current = soap(host, resource, TRANSFER+"Get")
    if field(current, "OptionsCleared") != "true":
        raise ProtocolError("Existing AMT boot options have not been cleared.")
    # AMT 16.1 rejects a partial representation with SchemaValidationError.
    # Preserve the controller's schema/order and only change BIOSSetup.
    flags = """BIOSPause BIOSSetup BootMediaIndex ConfigurationDataReset ElementName
        FirmwareVerbosity ForcedProgressEvents IDERBootDevice InstanceID LockKeyboard
        LockPowerButton LockResetButton LockSleepButton ReflashBIOS UseIDER UseSOL
        UseSafeMode UserPasswordBypass""".split()
    data = current.find(".//{"+AMT+resource+"}"+resource)
    if data is None or field(data,"RSEPassword"):
        raise ProtocolError("Cannot safely preserve firmware boot settings.")
    for name in flags:
        value = field(data, name)
        # A previous setup request can leave this bit set after OptionsCleared.
        if name == "BIOSSetup" and value in ("true", "1"):
            continue
        if not value or (name not in ("ElementName","InstanceID") and value not in ("false","0")):
            raise ProtocolError("Unexpected AMT boot setting: "+name)
    for name in ("SecureErase","PlatformErase","ForceWinREBoot","ForceUEFIHTTPSBoot",
                 "ForceUEFILocalPBABoot","UefiBootNumberOfParams"):
        if field(data,name) not in (None,"false","0"):
            raise ProtocolError("Conflicting AMT boot setting: "+name)
    data.find("{*}BIOSSetup").text = "true"
    # Intel AMT_BootSettingData.Put only applies after IsNextSingleUse.
    uri = CIM+"CIM_BootService"
    body = f"""<p:SetBootConfigRole_INPUT xmlns:p="{uri}">
<p:BootConfigSetting><a:Address>{ADDR}</a:Address><a:ReferenceParameters>
<w:ResourceURI>{CIM}CIM_BootConfigSetting</w:ResourceURI><w:SelectorSet>
<w:Selector Name="InstanceID">Intel(r) AMT: Boot Configuration 0</w:Selector>
</w:SelectorSet></a:ReferenceParameters></p:BootConfigSetting>
<p:Role>1</p:Role></p:SetBootConfigRole_INPUT>"""
    result = soap(host,"CIM_BootService",uri+"/SetBootConfigRole",body)
    if field(result,"ReturnValue") != "0":
        raise ProtocolError("AMT rejected the one-time boot role. Check boot flags before retrying.")
    soap(host, resource, TRANSFER+"Put", ET.tostring(data,encoding="unicode"))
    staged = soap(host,resource,TRANSFER+"Get")
    if field(staged,"BIOSSetup") != "true" or field(staged,"OptionsCleared") != "false":
        raise ProtocolError("AMT did not arm firmware setup. No power command sent.")


def power(host, action):
    if not power_lock.acquire(blocking=False):
        raise ProtocolError("A power action is in progress.")
    try:
        uefi = action.endswith("_uefi")
        action = action.removesuffix("_uefi")
        state = status_of(host)
        if (uefi or action in ("cycle","reset")) and state["state"] != ("8" if action == "on" else "2"):
            raise ProtocolError("Host power state changed or is unsuitable. Refresh first.")
        if state.get("available") and str(POWER[action]) not in state["available"]:
            raise ProtocolError(f"AMT does not currently offer {action}. Refresh after the host settles.")
        if uefi:
            setup_boot(host)
        return send_power(host,action)
    finally:
        power_lock.release()


def send_power(host, action):
    uri = CIM+"CIM_PowerManagementService"
    body = f"""<p:RequestPowerStateChange_INPUT xmlns:p="{uri}">
<p:PowerState>{POWER[action]}</p:PowerState><p:ManagedElement><a:Address>{ADDR}</a:Address>
<a:ReferenceParameters><w:ResourceURI>{CIM}CIM_ComputerSystem</w:ResourceURI><w:SelectorSet>
<w:Selector Name="CreationClassName">CIM_ComputerSystem</w:Selector>
<w:Selector Name="Name">ManagedSystem</w:Selector></w:SelectorSet></a:ReferenceParameters>
</p:ManagedElement></p:RequestPowerStateChange_INPUT>"""
    result = field(soap(host, "CIM_PowerManagementService", uri+"/RequestPowerStateChange", body), "ReturnValue")
    if result not in ("0", "4096"):
        detail = "AMT rejected this transition." if result == "2" else "Check host status."
        raise ProtocolError(f"AMT {action} (state {POWER[action]}) returned {result}. {detail}")
    return {"accepted": True}


async def request(fn,*args):
    try:
        return await asyncio.to_thread(fn,*args)
    except ProtocolError as e:
        raise HTTPException(409,str(e)) from None
    except (OSError, ValueError, KeyError, http.client.HTTPException, ET.ParseError):
        raise HTTPException(409,"Cannot confirm AMT response. Check host state before retrying.") from None


class Slot(BaseModel):
    slot: str


class Action(Slot):
    action: Literal["on","off","reset","cycle","on_uefi","reset_uefi","cycle_uefi"]


class Ticket(BaseModel):
    ticket: str
    background: bool = False


class StatusRequest(Slot):
    job: str | None = None


@router.get("/hosts", dependencies=local)
async def hosts():
    return [{"slot":k,"ip":v["ip"]} for k,v in (store.read() or {}).items()]


@router.post("/status", dependencies=local)
async def state(req:StatusRequest):
    if req.job is not None:
        entry = operations.get(req.slot)
        if not entry or req.job != entry[0]:
            raise HTTPException(409,"Unknown power request. Check host state.")
        return entry[1].result() if entry[1].done() else {"running": True}
    return await request(status_of,target(req.slot))


@router.post("/inventory", dependencies=local)
async def inventory(req:Slot):
    host = target(req.slot)
    get = "http://schemas.xmlsoap.org/ws/2004/09/transfer/Get"
    chassis = await request(soap, host, "CIM_Chassis", get)
    kvm = await request(soap, host, "CIM_KVMRedirectionSAP", get)
    return {"model":field(chassis,"Model"), "manufacturer":field(chassis,"Manufacturer"),
            "kvm":field(kvm,"EnabledState")}


@router.post("/boot", dependencies=local)
async def boot(req:Slot):
    return await request(firmware_event,target(req.slot))


@router.post("/prepare", dependencies=local)
async def prepare(req:Action):
    target(req.slot)
    ticket = secrets.token_hex(24)
    pending[req.slot] = (ticket, req.action, time.monotonic()+30)
    return {"ticket":ticket}


def running(slot):
    return slot in operations and not operations[slot][1].done()


async def perform(slot, host, action):
    # The browser closes its own video first. Never evict another viewer.
    for _ in range(25):
        if slot not in busy:
            break
        await asyncio.sleep(.2)
    if slot in busy:
        return {"error":"Close the active video session first."}
    try:
        return await request(power,host,action)
    except HTTPException as exc:
        return {"error":exc.detail}
    except Exception:
        return {"error":"Power result unknown. Check host state."}


@router.post("/power", dependencies=local)
async def submit(req:Ticket):
    for slot,(ticket,action,expires) in list(pending.items()):
        if ticket==req.ticket and expires>time.monotonic():
            del pending[slot]
            if running(slot):
                raise HTTPException(409,"Power operation already in progress.")
            job = secrets.token_hex(16)
            task = asyncio.create_task(perform(slot,target(slot),action))
            operations[slot] = (job,task)
            if req.background:
                return {"job":job}
            result = await asyncio.shield(task)
            if "error" in result:
                raise HTTPException(409,result["error"])
            return result
    raise HTTPException(409,"Confirmation expired.")


async def redirect(reader, writer, host, *, storage=False):
    read = reader.readexactly
    service = "storage" if storage else "KVM"
    writer.write(b"\x10\0\0\0IDER" if storage else b"\x10\x01\0\0KVMR")
    reply = await read(4)
    if reply[:2] != b"\x11\0":
        raise ProtocolError(f"Intel {service} refused the session (code {reply[1]}).")
    await read((await read(9))[-1])

    async def exchange(kind, *fields):
        payload = b"".join(bytes([len(f.encode())])+f.encode() for f in fields)
        writer.write(struct.pack("<B3xBI",19,kind,len(payload))+payload)
        header = await read(9)
        size = int.from_bytes(header[5:], "little")
        if header[0]!=20 or header[4]!=kind or size>4096:
            raise ProtocolError("Invalid AMT redirection response.")
        return header[1], await read(size)

    _, methods = await exchange(0)
    if 4 not in methods:
        raise ProtocolError(f"{service} Digest unavailable.")
    user, uri = host["user"], "/RedirectionService"
    status, data = await exchange(4,user,"","",uri,"","","","")
    parts = []
    while data:
        parts.append(data[1:1+data[0]].decode())
        data = data[data[0]+1:]
    if status!=1 or len(parts)!=3 or parts[2]!="auth":
        raise ProtocolError(f"Unsupported {service} challenge.")
    realm,nonce,qop=parts
    cnonce=secrets.token_hex(16)
    status,_=await exchange(4,user,realm,nonce,uri,cnonce,"00000001",digest(host,realm,nonce,uri,cnonce),qop)
    if status:
        raise ProtocolError(f"Firmware rejected {service} authentication.")
    if storage:
        return  # The Pi's disc worker sends OPEN_SESSION after authentication.
    writer.write(b"\x40"+bytes(7))
    if (await read(8))[0]!=65:
        raise ProtocolError("Firmware did not start KVM redirection.")


async def framebuffer(reader, writer):
    read = reader.readexactly
    if not (await read(12)).startswith(b"RFB "):
        raise ProtocolError("Missing video handshake.")
    writer.write(b"RFB 003.008\n")
    types = await read((await read(1))[0])
    if 1 not in types:
        raise ProtocolError("Unsupported RFB mode after AMT authentication.")
    writer.write(b"\x01")
    if await read(4) != bytes(4):
        raise ProtocolError("Video handshake rejected.")
    writer.write(b"\x01")
    info = await read(24)
    width, height = struct.unpack("!HH", info[:4])
    length = int.from_bytes(info[20:], "big")
    if length > 4096:
        raise ProtocolError("Invalid framebuffer name.")
    await read(length)
    # RGB565 little endian. Only request raw tiles and desktop size changes.
    writer.write(struct.pack("!BBHii", 2, 0, 2, 0, -223))
    writer.write(struct.pack("!B3xBBBBHHHBBB3x", 0, 16, 16, 0, 1, 31, 63, 31, 11, 5, 0))
    return width, height


# Intel RFB extension, scoped to this viewer connection. Only the server
# generates these commands. Never accept arbitrary CutText from a browser.
KVM_EXT = b"\0KvmExtCmd\0"
GET_CAPTURE = KVM_EXT + b"\x01"
NATIVE_CAPTURE = KVM_EXT + b"\x02\x01"


def request_capture(writer, command):
    writer.write(struct.pack("!B3xI", 6, len(command)) + command)


async def frames(ws, reader, writer, width, height):
    read = reader.readexactly
    full = True
    requested_native = False
    while True:
        if not (0 < width <= 4096 and 0 < height <= 2160):
            raise ProtocolError("Unsupported resolution.")
        if full:
            await ws.send_json(dict(width=width, height=height))
            if width >= 1920 and height >= 1080:
                request_capture(writer, GET_CAPTURE)
        writer.write(struct.pack("!BBHHHH", 3, int(not full), 0, 0, width, height))
        await writer.drain()
        full = False
        while (kind := (await read(1))[0]) in (2, 3):
            if kind == 2:  # bell
                continue
            length = struct.unpack("!3xI", await read(7))[0]
            if length > 4096:
                raise ProtocolError("Oversized RFB text response.")
            msg = await read(length)
            if len(msg) == len(GET_CAPTURE)+2 and msg.startswith(GET_CAPTURE) and msg[-1] in (0, 1):
                active = bool(msg[-1])
                await ws.send_json({"decimated": active})
                # Some controllers acknowledge the request but still decimate.
                # Only a state report can clear the warning. Never retry in a loop.
                if active and not requested_native and msg[-2] in (2, 3):
                    requested_native = True
                    request_capture(writer, NATIVE_CAPTURE)
                    await writer.drain()
            elif msg == KVM_EXT + b"\x02\x00" and requested_native:
                request_capture(writer, GET_CAPTURE)
                await writer.drain()
        if kind != 0:
            raise ProtocolError(f"Unexpected RFB message {kind}.")
        count = struct.unpack("!xH", await read(3))[0]
        block = bytearray()
        for _ in range(count):
            rect = await read(12)
            x, y, w, h, encoding = struct.unpack("!HHHHi", rect)
            if encoding == -223:
                width, height, full = w, h, True
                break
            if encoding != 0 or not w or not h or x+w > width or y+h > height:
                raise ProtocolError("Invalid framebuffer tile.")
            # Keep each binary frame well below the WebSocket size limit.
            rows = max(1, 131072 // w)
            for offset in range(0, h, rows):
                lines = min(rows, h-offset)
                block.extend(struct.pack("!HHHH",x,y+offset,w,lines))
                block.extend(await read(w*lines*2))
                if len(block) >= 262144:
                    await ws.send_bytes(bytes(block))
                    block.clear()
        if block:
            await ws.send_bytes(bytes(block))
        if not count:
            await asyncio.sleep(.08)


async def controls(ws, writer):
    while True:
        msg = await ws.receive_bytes()
        if not ((len(msg) == 8 and msg[0] == 4 and msg[1] <= 1)
                or (len(msg) == 6 and msg[0] == 5)):
            raise ProtocolError("Unsupported input packet.")
        writer.write(msg)
        await writer.drain()


def bound_stall(sock):
    # A quiet, static setup screen is normal. Bound only dead TCP peers
    # and unacknowledged writes, not the time between framebuffer updates.
    for level,name,value in ((socket.SOL_SOCKET,"SO_KEEPALIVE",1),
                             (socket.IPPROTO_TCP,"TCP_KEEPIDLE",12),
                             (socket.IPPROTO_TCP,"TCP_KEEPINTVL",4),
                             (socket.IPPROTO_TCP,"TCP_KEEPCNT",3),
                             (socket.IPPROTO_TCP,"TCP_USER_TIMEOUT",18000)):
        if hasattr(socket,name):
            try:
                sock.setsockopt(level,getattr(socket,name),value)
            except OSError:
                pass


async def storage_rx(ws, reader):
    while data := await reader.read(65536):
        await ws.send_bytes(data)


async def storage_tx(ws, writer):
    while True:
        data = await ws.receive_bytes()
        if not data or len(data) > 65536:
            raise ProtocolError("Invalid storage frame.")
        writer.write(data)
        await writer.drain()


@router.websocket("/ider/{slot}")
async def storage_session(ws: WebSocket, slot: str):
    await relay(ws, slot, storage=True)


@router.websocket("/screen/{slot}")
async def screen(ws: WebSocket, slot: str):
    await relay(ws, slot, storage=False)


async def relay(ws, slot, *, storage):
    # Video reconnects on power transitions. A virtual drive must survive them.
    occupied = drives if storage else busy
    await ws.accept()
    if running(slot):
        await ws.send_json({"error":"Power operation in progress."})
        await ws.close()
        return
    if slot in occupied:
        await ws.send_json({"error":"A session is already open for this host."})
        await ws.close()
        return
    occupied.add(slot)
    task = asyncio.current_task()
    connections.add(task)
    writer = None
    tasks = set()
    stage = "TLS connection"
    try:
        host = target(slot)
        async with asyncio.timeout(30):
            reader, writer = await asyncio.open_connection(host["ip"], 16995, ssl=tls())
            verify(writer.get_extra_info("ssl_object"), host)
            bound_stall(writer.get_extra_info("socket"))
            stage = "storage redirection" if storage else "KVM redirection"
            await redirect(reader, writer, host, storage=storage)
            if not storage:
                stage = "video handshake"
                size = await framebuffer(reader, writer)
        if storage:
            stage = "storage stream"
            tasks = {asyncio.create_task(storage_rx(ws, reader)),
                     asyncio.create_task(storage_tx(ws, writer))}
        else:
            stage = "video stream"
            tasks = {asyncio.create_task(frames(ws,reader,writer,*size)),
                     asyncio.create_task(controls(ws,writer))}
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            t.result()
    except WebSocketDisconnect:
        pass
    except ProtocolError as e:
        await ws.send_json({"error":str(e)})
    except TimeoutError:
        await ws.send_json({"error":f"AMT {stage} timed out."})
    except (OSError, EOFError):
        await ws.send_json({"error":f"Connection lost during AMT {stage}."})
    except (ValueError, HTTPException, KeyError):
        await ws.send_json({"error":"Check the selected AMT host configuration."})
    finally:
        for t in tasks:
            t.cancel()
        if writer:
            writer.close()
        connections.discard(task)
        occupied.discard(slot)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await ws.close()
        except (RuntimeError, WebSocketDisconnect):
            pass
