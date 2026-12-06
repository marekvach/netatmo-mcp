import os, json, time, threading, tempfile, re
from pathlib import Path
import httpx
from mcp.server.fastmcp import FastMCP

secret = os.environ["MCP_SECRET"]
if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", secret):
    raise RuntimeError("MCP_SECRET must be a random URL-safe secret of at least 43 characters")
folder = Path("/data")
if not folder.is_mount():
    raise RuntimeError("Mount a persistent Railway volume at /data")
path = folder / "tokens.json"
lock = threading.RLock()
base = "https://api.netatmo.com"
mcp = FastMCP("Netatmo", host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), streamable_http_path="/"+secret+"/mcp", stateless_http=True, json_response=True)

def load():
    if path.exists():
        return json.loads(path.read_text())
    return {"access_token":os.environ["NETATMO_ACCESS_TOKEN"],"refresh_token":os.environ["NETATMO_REFRESH_TOKEN"],"expires_at":0}

def refresh(t):
    r = httpx.post(base+"/oauth2/token",data={"grant_type":"refresh_token","refresh_token":t["refresh_token"],"client_id":os.environ["NETATMO_CLIENT_ID"],"client_secret":os.environ["NETATMO_CLIENT_SECRET"]},timeout=20)
    if r.status_code != 200:
        raise RuntimeError("Netatmo refresh failed: HTTP "+str(r.status_code))
    d = r.json()
    t = {"access_token":d["access_token"],"refresh_token":d.get("refresh_token",t["refresh_token"]),"expires_at":time.time()+int(d.get("expires_in",3600))}
    fd,tmp = tempfile.mkstemp(dir=folder)
    with os.fdopen(fd,"w") as f:
        json.dump(t,f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp,path)
    return t

def api(endpoint,params=None,write=False):
    with lock:
        t = load()
        if t.get("expires_at",0)<time.time()+60:
            t=refresh(t)
        for attempt in range(2):
            r=httpx.request("POST" if write else "GET",base+"/api/"+endpoint,params=None if write else params,data=params if write else None,headers={"Authorization":"Bearer "+t["access_token"]},timeout=30)
            if r.status_code==401 and attempt==0:
                t=refresh(t)
                continue
            if r.status_code!=200:
                raise RuntimeError("Netatmo API HTTP "+str(r.status_code))
            d=r.json()
            if "error" in d:
                raise RuntimeError("Netatmo API error")
            return d.get("body",d)

def modules():
    for s in api("getstationsdata").get("devices",[]):
        yield s,s
        for m in s.get("modules",[]):
            yield s,m

@mcp.tool()
def get_devices()->list[dict]:
    """List weather stations and modules with IDs for historical queries."""
    return [{"station_id":s.get("_id"),"module_id":m.get("_id"),"name":m.get("module_name") or m.get("station_name"),"type":m.get("type"),"measurements":m.get("data_type",[])} for s,m in modules()]

@mcp.tool()
def get_current_weather()->list[dict]:
    """Latest weather readings with timestamps."""
    return [{"station":s.get("station_name"),"module":m.get("module_name") or m.get("station_name"),"readings":m.get("dashboard_data",{}),"reachable":m.get("reachable")} for s,m in modules()]

@mcp.tool()
def get_battery_status()->list[dict]:
    """Battery percentages and reachability where available."""
    return [{"module":m.get("module_name") or m.get("station_name"),"battery_percent":m.get("battery_percent"),"reachable":m.get("reachable")} for s,m in modules()]

@mcp.tool()
def get_air_quality()->list[dict]:
    """Latest CO2, temperature, humidity and noise where available."""
    return [{"module":m.get("module_name") or m.get("station_name"),"readings":{k:v for k,v in m.get("dashboard_data",{}).items() if k in ("CO2","Temperature","Humidity","Noise","time_utc")}} for s,m in modules()]

@mcp.tool()
def get_measurements(device_id:str,measurement_types:str,date_begin:int,date_end:int,module_id:str="",scale:str="1hour")->dict:
    """Historical measurements: station ID, comma-separated measurement types, Unix timestamps in seconds, optional module ID and scale. Up to 1024 points."""
    if date_end<=date_begin or scale not in ("max","30min","1hour","3hours","1day","1week","1month"):
        raise ValueError("Invalid dates or scale")
    p={"device_id":device_id,"type":measurement_types,"scale":scale,"date_begin":date_begin,"date_end":date_end,"limit":1024,"optimize":"false"}
    if module_id and module_id!=device_id:
        p["module_id"]=module_id
    return {"measurements":api("getmeasure",p),"limit":1024}

@mcp.tool()
def get_heating_homes()->list[dict]:
    """List Netatmo Energy homes, rooms and heating modules. Read-only."""
    return api("homesdata").get("homes",[])

@mcp.tool()
def get_thermostat_status(home_id:str="")->list[dict]:
    """Read heating status, measured and target temperatures, modes, boiler activity and battery information where available. If home_id is omitted, query all homes."""
    ids=[home_id] if home_id else [h["id"] for h in api("homesdata").get("homes",[]) if h.get("id")]
    return [api("homestatus",{"home_id":i}).get("home",{}) for i in ids]

def heating_room(home_id,room_id):
    homes=get_thermostat_status(home_id)
    matches=[(h["id"],r["id"]) for h in homes for r in h.get("rooms",[]) if "therm_setpoint_temperature" in r and (not room_id or r.get("id")==room_id)]
    if len(matches)!=1:
        raise ValueError("Select exactly one heating room using home_id and room_id")
    return matches[0]

@mcp.tool()
def set_temperature(temperature:float,duration_minutes:int=180,home_id:str="",room_id:str="")->dict:
    """Set a temporary heating target in Celsius only when explicitly requested. Defaults to three hours."""
    if not 7<=temperature<=30 or not 5<=duration_minutes<=1440:
        raise ValueError("Temperature must be 7-30 C and duration 5-1440 minutes")
    h,r=heating_room(home_id,room_id)
    end=int(time.time())+duration_minutes*60
    result=api("setroomthermpoint",{"home_id":h,"room_id":r,"mode":"manual","temp":temperature,"endtime":end},write=True)
    return {"requested_temperature":temperature,"endtime":end,"api_response":result,"status":get_thermostat_status(h)}

@mcp.tool()
def resume_heating_schedule(home_id:str="",room_id:str="")->dict:
    """Resume the selected room heating schedule only when explicitly requested."""
    h,r=heating_room(home_id,room_id)
    result=api("setroomthermpoint",{"home_id":h,"room_id":r,"mode":"home"},write=True)
    return {"api_response":result,"status":get_thermostat_status(h)}

def camera_list(home_id=""):
    return [{"home_id":h["id"],**{k:v for k,v in m.items() if k in ("id","type","name","monitoring","floodlight","wifi_state","wifi_strength","sd_status","alim_status","firmware_revision","reachable")}} for h in get_thermostat_status(home_id) for m in h.get("modules",[]) if m.get("type") in ("NOC","NACamera","NDB")]

@mcp.tool()
def get_cameras(home_id:str="")->list[dict]:
    """Read camera status, monitoring, floodlight, Wi-Fi and SD card state."""
    return camera_list(home_id)

@mcp.tool()
def get_camera_events(home_id:str="",limit:int=100)->dict:
    """Retrieve recent camera events. Results are limited by the API; do not assume complete daily coverage."""
    if not 1<=limit<=100:
        raise ValueError("Limit must be 1-100")
    ids=list(dict.fromkeys(c["home_id"] for c in camera_list(home_id)))
    events=[]
    for h in ids:
        body=api("getevents",{"home_id":h,"size":limit})
        rows=body.get("events",[])
        for e in rows:
            events.append({k:e[k] for k in ("id","event_id","time","type","camera_id","module_id","message","event_list","subevents") if k in e})
    return {"events":events,"limit_per_home":limit,"coverage":"Recent events only; notification delivery counts are not available."}

if __name__=="__main__":
    import uvicorn
    uvicorn.run(mcp.streamable_http_app(),host="0.0.0.0",port=int(os.environ.get("PORT","8080")),access_log=False)
