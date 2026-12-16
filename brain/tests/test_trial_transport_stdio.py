"""Exercise the canonical stdio code with an authored Python peer, not Codex.

The peer fabricates inventories, boundary results, Hippo calls and native usage.
These tests cannot qualify those claims or demonstrate actual model-thread use.
"""

import json
import sys
from pathlib import Path

from hippo_brain.bench import agent_benefit_trial as trial
from tests import test_trial_admission as admission
from tests import test_trial_transport_runtime as runtime

frozen_trial = admission.frozen_trial
harness = runtime.harness
_REAL_RUN_ARM = trial.run_arm


def test_stdio_peer_reads_private_provider_config_and_uses_shared_listener(harness, monkeypatch):
    h = harness
    original = Path(h.spec["arms"]["treatment"]["root"]) / "original-task.txt"
    arguments = trial.query_arguments(original.read_text(), h.spec["original_project"])
    peer = h.output.parent / "authored-appserver.py"
    peer.write_text(
        f"#!{sys.executable}\n"
        + f"TOOLS = {sorted(trial.TOOLS)!r}\nARGUMENTS = {arguments!r}\n"
        + """import http.client,json,os,sys,tomllib
from pathlib import Path
from urllib.parse import urlsplit
root=Path.cwd().parent
home=Path(os.environ['CODEX_HOME'])
assert home.parent == root/'request-transport'
assert os.environ['TMPDIR'] == str(home/'tmp')
assert not {'OPENAI_API_KEY','TYPESAFE_API_KEY','HTTP_PROXY','HTTPS_PROXY'} & os.environ.keys()
config=tomllib.loads((home/'config.toml').read_text())
provider=config['model_providers'][config['model_provider']]
arm=root.name

def send(value):
    print(json.dumps(value),flush=True)

for line in sys.stdin:
    request=json.loads(line)
    method,ident=request['method'],request.get('id')
    if ident is None:
        continue
    result={}
    if method=='thread/start':
        result={'thread':{'id':'authored-'+arm}}
    elif method=='mcpServerStatus/list':
        result={'data': [] if arm=='control' else [{'name':'hippo','runtimeStatus':'connected','tools':{name:{} for name in TOOLS}}]}
    elif method=='command/exec':
        result={'exitCode':0,'stdout':'boundaries_denied\\n'}
    send({'id':ident,'result':result})
    if method=='turn/start':
        url=urlsplit(provider['base_url'])
        conn=http.client.HTTPConnection(url.hostname,url.port,timeout=5)
        body={'model':config['model'],'stream':True,'store':False,'input':[{'type':'message','role':'user','content':[{'type':'input_text','text':'authored '+arm}]}]}
        headers={**provider['http_headers'],'content-type':'application/json'}
        conn.request('POST','/responses',body=json.dumps(body),headers=headers)
        response=conn.getresponse()
        assert response.status==200
        assert b'response.completed' in response.read()
        conn.close()
        if arm=='treatment':
            send({'method':'item/completed','params':{'item':{'type':'mcpToolCall','server':'hippo','tool':'agent_query','arguments':ARGUMENTS,'status':'completed','result':{'isError':False,'content':[]}}}})
        send({'method':'thread/tokenUsage/updated','params':{'tokenUsage':{'total':{'totalTokens':10,'inputTokens':8,'cachedInputTokens':0,'outputTokens':2}}}})
        send({'method':'turn/completed','params':{'turn':{'status':'completed'}}})
"""
    )
    peer.chmod(0o700)
    h.spec["codex"] = str(peer)

    def version(spec, timeout=trial.CODEX_VERSION_SECONDS):
        assert spec["codex"] == str(peer)
        return "codex-cli " + h.contract["codex_version"]

    monkeypatch.setattr(trial, "codex_version", version)
    monkeypatch.setattr(trial, "run_arm", _REAL_RUN_ARM)
    for key in ("OPENAI_API_KEY", "TYPESAFE_API_KEY", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.setenv(key, "authored-not-a-credential")
    report = trial.run_pair(h.spec, h.contract, h.output)
    assert len(report["rows"]) == 2
    assert all(row["terminal"] == "completed" for row in report["rows"])
    assert all(row["cleanup_verified"] for row in report["rows"])
    assert all(row["request_transport_completed"] for row in report["rows"])
    assert len(h.upstream) == 2
    assert report["request_transport"]["state"]["settled_tokens"] == 20
    assert report["request_transport"]["listener_cleanup_verified"] is True
    assert report["model_thread_path_verified"] is False
    for arm, definition in h.spec["arms"].items():
        events = [
            json.loads(line) for line in (h.output / f"{arm}.rpc.jsonl").read_text().splitlines()
        ]
        assert any(event.get("sent", {}).get("method") == "turn/start" for event in events)
        assert not list((Path(definition["root"]) / "request-transport").iterdir())
