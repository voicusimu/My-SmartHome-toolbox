import asyncio, importlib.util, os
os.environ.update(PI_IP="192.0.2.10", INTERCOM_IP="192.0.2.20", INTERCOM_SIP_ID="FGIC-EXAMPLE")
from pathlib import Path
spec=importlib.util.spec_from_file_location('adapter',Path(__file__).resolve().parents[1] / 'hillhouse-audio-auto.py')
m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
m.HANGUP_DELAY=.25; m.BUSY_RETRY_DELAY=.25
async def run():
    log=[]; conn=asyncio.Event(); writer=None; selected=None; active=None; count=0; reject_next=False
    async def event(t, aor, cid, peer=None, param=None):
        msg={"event":True,"type":t,"accountaor":aor,"id":cid}
        if peer: msg["peeruri"]=peer
        if param: msg["param"]=param
        writer.write(m.netstring(msg)); await writer.drain()
    async def server(reader,w):
        nonlocal writer,selected,active,count,reject_next
        writer=w; conn.set()
        try:
            while True:
                q=await m.read_netstring(reader); cmd=q["command"]; param=q.get("params")
                log.append((cmd,param))
                if cmd=="uafind": selected=param
                elif cmd=="accept":
                    assert selected==m.REGISTERED_AOR
                    active=(selected,"incoming")
                    await event("CALL_ESTABLISHED",*active)
                elif cmd=="dial":
                    assert selected==m.DIRECT_AOR
                    count+=1
                    active=(selected,"out"+str(count))
                    if reject_next:
                        reject_next=False
                        await event("CALL_CLOSED",*active,param="486 Busy Here")
                        active=None
                    else: await event("CALL_ESTABLISHED",*active)
                elif cmd=="hangup":
                    assert active and selected==active[0]
                    await event("CALL_CLOSED",*active,param="terminated")
                    active=None
                w.write(m.netstring({"response":True,"ok":True,"token":q["token"]}))
                await w.drain()
        except (asyncio.IncompleteReadError,ConnectionError): pass
        finally: w.close()
    ctrl=await asyncio.start_server(server,"127.0.0.1",0)
    m.SIP_CONTROL_PORT=ctrl.sockets[0].getsockname()[1]
    b=m.Bridge()
    mic=await asyncio.start_server(b.microphone_client,"127.0.0.1",0)
    talk=await asyncio.start_server(b.talk_client,"127.0.0.1",0)
    p=asyncio.create_task(b.call_manager())
    async def connect(s): return (await asyncio.open_connection("127.0.0.1",s.sockets[0].getsockname()[1]))[1]
    async def close(w): w.close(); await w.wait_closed()
    await asyncio.wait_for(conn.wait(),2)
    # Ordinary preview must start from a fresh microphone socket alone.
    stale=await connect(mic)
    await asyncio.sleep(.5)
    assert log[-1]==("dial",m.SIP_TARGET)
    t0=await connect(talk); await asyncio.sleep(.4)
    await close(t0); await asyncio.sleep(1.0)
    assert log[-1]==("hangup",None)
    log.clear()
    await event("CALL_INCOMING",m.REGISTERED_AOR,"incoming",m.GATE_PEER)
    await asyncio.sleep(.5); assert log==[],log
    fresh=await connect(mic); await asyncio.sleep(.5)
    assert b.call_established,log
    t=await connect(talk); await asyncio.sleep(.5)
    assert ("accept",None) in log and not any(x[0]=="dial" for x in log),log
    await close(t); await asyncio.sleep(1.0); assert log[-1]==("hangup",None)
    assert b.listeners
    await close(fresh)
    m2=await connect(mic); await asyncio.sleep(.5)
    assert log[-1]==("dial",m.SIP_TARGET)
    await close(m2); await asyncio.sleep(1.0)
    assert log[-1]==("hangup",None)
    await event("CALL_INCOMING",m.REGISTERED_AOR,"expired",m.GATE_PEER)
    await event("CALL_CLOSED",m.REGISTERED_AOR,"expired",param="timeout")
    await asyncio.sleep(.3)
    reject_next=True
    t=await connect(talk); await asyncio.sleep(1.3)
    assert sum(x[0]=="dial" for x in log)==3,log
    await close(t); await asyncio.sleep(1.0)
    await event("CALL_INCOMING",m.REGISTERED_AOR,"foreign","sip:other@lan")
    await asyncio.sleep(.4); assert b.pending_incoming is None
    await close(stale)
    p.cancel(); await asyncio.gather(p,return_exceptions=True)
    for s in (ctrl,mic,talk): s.close(); await s.wait_closed()
    print("PASS: unattended incoming waits; camera accepts; hangup; direct preview; busy retry; caller filter")
asyncio.run(run())
