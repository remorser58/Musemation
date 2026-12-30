"""Print configuration fragments. Never open accounts or edit other tools' settings."""
import argparse
import json
import os
from pathlib import Path
import re
import sys

from ledger import VERSION
import api_product
import host_os
import omp_profile
from worker import catalog, GUIDE


def omp():
    home = Path(os.getenv("MUSEMATION_HOME") or "~/.musemation").expanduser().resolve()
    return {"mcpServers":{"musemation":{
        "command":sys.executable,
        "args":["-B",str(Path(__file__).resolve().with_name("client.py")),"mcp"],
        "env":{"MUSEMATION_HOME":str(home), "MUSEMATION_PORT":api_product.owner_port(home)}
    }}}


def connector(host, workspace="none", skills=False):
    """skills: the server runs with --omp-profile, so receive carries the profile and skill_read exists."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]",host):
        raise ValueError("Use a DNS name without a scheme, port or path")
    base = {"type":"string"}
    payloads = {
        "reserve":{"available":{"type":"boolean"},"reason":base,"id":base,
                   "ticket":base,"role":base,"accept_by":{"type":"integer"}},
        "receive":{"id":base,"role":base,"deadline":{"type":"integer"},
                   "instructions":base,"input":base,"workspace":base},
        "report":{"id":base,"state":base,"replay":{"type":"boolean"}},
    }
    paths = {}
    for tool in catalog(workspace, skills):
        name = tool["name"]
        schema = dict(tool["inputSchema"])
        if not schema.get("required"):
            schema.pop("required",None)
        shape = {"type":"object"}
        if name in payloads:
            shape.update(properties=payloads[name],additionalProperties=False)
        operation = {"operationId":name, "description":tool["description"],
                     "requestBody":{"required":True,"content":{"application/json":{"schema":schema}}},
                     "responses":{"200":{"description":"Success","content":{"application/json":{"schema":shape}}},
                                  "default":{"description":"Stop. Do not resend this task."}}}
        paths["/work/"+name] = {"post":operation}
    return {"openapi":"3.0.3","info":{"title":"Musemation","version":VERSION,
                     "description":omp_profile.GUIDE if skills else GUIDE},
            "servers":[{"url":"https://"+host}],
            "paths":paths,"security":[{"worker_key":[]}],
            "components":{"securitySchemes":{"worker_key":{"type":"http","scheme":"bearer"}}}}


if __name__ == "__main__":
    host_os.utf8_streams()
    ap = argparse.ArgumentParser()
    commands = ap.add_subparsers(dest="target",required=True)
    commands.add_parser("omp")
    spec = commands.add_parser("connector")
    spec.add_argument("host", type=str.lower)
    spec.add_argument("--workspace", choices=("none","read","write","exec"),default="none")
    spec.add_argument("--omp-profile", action="store_true", help="The server runs with --omp-profile.")
    args = ap.parse_args()
    try:
        cfg = omp() if args.target == "omp" else connector(args.host, args.workspace, args.omp_profile)
    except ValueError as exc:
        ap.error(str(exc))
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
