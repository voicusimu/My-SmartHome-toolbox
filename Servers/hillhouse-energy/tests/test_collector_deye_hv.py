import importlib.util
from pathlib import Path
s=importlib.util.spec_from_file_location("collector",Path(__file__).resolve().parents[1]/"collector-deye-hv.py")
c=importlib.util.module_from_spec(s);s.loader.exec_module(c)
# Synthetic values only; no user measurements.
r={i:0 for a,n in c.BLOCKS for i in range(a,a+n)}
r.update({598:2300,599:2310,600:2320,588:60,587:6000,590:65511,591:65531,
          607:500,619:65036,625:65036,653:1000,672:100,673:200})
class Device:
    calls=[]
    def read_holding_registers(self,a,n):
        self.calls.append((a,n));return [r[i] for i in range(a,a+n)]
d=Device();p=c.convert(c.read_blocks(d),10,10)
assert d.calls==list(c.BLOCKS)
assert p["deye_grid"]["ct_total"]==-500 and p["deye_battery"]["power"]==-250
assert p["deye_battery"]["nominal_energy"]==6
assert p["deye_pv_raw"]["power_1"]==100
assert p["deye_load"]["non_load_delta"]==-1000
lines=c.make_body({"location":"demo","inverter":"hv"},p,1234).splitlines()
assert len(lines)==5 and all("location=demo,inverter=hv" in l and l.endswith(" 1234") for l in lines)
try:c.convert(dict(r,**{} ) | {588:101},10)
except ValueError:pass
else:raise AssertionError("Invalid SOC accepted")
class Short:
    def read_holding_registers(self,*_):return [0]
try:c.read_blocks(Short())
except ValueError:pass
else:raise AssertionError("Short read accepted")
print("Direct collector PASS: exact read-only block addresses, signed values, raw PV scaling, complete point timestamp, invalid and partial input rejection")
