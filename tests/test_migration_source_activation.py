import hashlib
from pathlib import Path
from unittest.mock import patch

from mcd_agent import instance_migrate as migration


def state_fixture(tmp_path, *, tls=True, hidden=False):
    available=tmp_path/'available';enabled=tmp_path/'enabled'
    available.mkdir();enabled.mkdir()
    config=available/'zz-mcd-migration-maintenance-0000m.conf'
    content='server {\n listen 80;\n server_name selected.example.invalid;\n location / { return 503; }\n}\n'
    if tls:
        content+='server {\n listen 443 ssl;\n server_name selected.example.invalid;\n location / { return 503; }\n}\n'
    config.write_text(content)
    link=enabled/('.mcd-maintenance.conf' if hidden else 'selected.conf')
    link.symlink_to(config)
    return {'maintenance_config':str(config),'active_link':str(link),'domains':['selected.example.invalid']}, config, link


def test_hidden_link_and_static_bytes_are_not_effective_activation(tmp_path):
    state,config,link=state_fixture(tmp_path,hidden=True)
    assert migration._source_maintenance_link_active(state)
    assert migration._source_maintenance_vhost_is_static(state)
    with patch.object(migration,'_run',return_value=(0,'# configuration file /etc/nginx/nginx.conf:\ninclude sites-enabled/*;\n')),patch.object(migration,'_probe_source_503',side_effect=AssertionError('inactive vhost must not be probed as active')):
        proof=migration._source_activation_proof(state)
    assert proof['ok'] is False and proof['nginx_config_included'] is False


def test_selected_effective_config_requires_http_and_https_domain_probes(tmp_path):
    state,config,link=state_fixture(tmp_path)
    def probe(domain,scheme,body):
        assert domain=='selected.example.invalid' and body==migration._maintenance_page().encode()
        return {'domain':domain,'scheme':scheme,'status':503,'body_sha256':hashlib.sha256(body).hexdigest(),'verified':True}
    with patch.object(migration,'_run',return_value=(0,f'# configuration file {link}:\n'+config.read_text())),patch.object(migration,'_probe_source_503',side_effect=probe) as calls:
        proof=migration._source_activation_proof(state)
    assert proof['ok'] and proof['nginx_config_included'] and proof['http_503_verified'] and proof['https_required'] and proof['https_503_verified']
    assert [call.args[1] for call in calls.call_args_list]==['http','https']


def test_https_or_http_failure_blocks_effective_activation(tmp_path):
    state,config,link=state_fixture(tmp_path)
    for failed in ('http','https'):
        with patch.object(migration,'_run',return_value=(0,f'# configuration file {link}:\n'+config.read_text())),patch.object(migration,'_probe_source_503',side_effect=lambda domain,scheme,body: {'verified':scheme!=failed,'domain':domain,'scheme':scheme,'status':200 if scheme==failed else 503}):
            assert migration._source_activation_proof(state, readiness_timeout_sec=0)['ok'] is False


def test_plain_http_does_not_invent_https_proof(tmp_path):
    state,config,link=state_fixture(tmp_path,tls=False)
    with patch.object(migration,'_run',return_value=(0,f'# configuration file {link}:\n'+config.read_text())),patch.object(migration,'_probe_source_503',return_value={'verified':True}):
        proof=migration._source_activation_proof(state)
    assert proof['ok'] and proof['http_503_verified'] and not proof['https_required'] and not proof['https_503_verified']


def test_real_local_probe_requires_503_and_exact_body_and_selected_host():
    import http.server, threading
    seen=[]
    class Handler(http.server.BaseHTTPRequestHandler):
        status=503
        content=migration._maintenance_page().encode()
        def log_message(self,*_): pass
        def do_GET(self):
            seen.append(self.headers.get('Host'))
            self.send_response(self.status);self.end_headers();self.wfile.write(self.content)
    server=http.server.HTTPServer(('127.0.0.1',0),Handler)
    worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
    try:
        assert migration._probe_source_503('selected.example.invalid','http',Handler.content,port=server.server_port)['verified']
        Handler.status=200
        assert not migration._probe_source_503('selected.example.invalid','http',Handler.content,port=server.server_port)['verified']
        Handler.status=503;Handler.content=b'wrong static page'
        assert not migration._probe_source_503('selected.example.invalid','http',migration._maintenance_page().encode(),port=server.server_port)['verified']
    finally:
        server.shutdown();worker.join();server.server_close()
    assert seen==['selected.example.invalid']*3


def test_quiesce_rolls_back_ignored_hidden_vhost_before_task_drain(tmp_path):
    from test_instance_migrate_probe import InstanceMigrateProbeTests
    fixture=InstanceMigrateProbeTests()
    uid,code,domain,root,original,before,active,available,enabled,install,cfg=fixture._source_migration_fixture(str(tmp_path))
    hidden=active.with_name('.'+active.name);active.rename(hidden)
    class Inventory:
        def __init__(self,*_): pass
        def list_instances(self): return [install]
    with patch.object(migration,'NGINX_SITES_AVAILABLE',available),patch.object(migration,'NGINX_SITES_ENABLED',enabled),patch.object(migration,'MIGRATION_SOURCE_STATE_ROOT',tmp_path/'ledger'),patch.object(migration,'MIGRATION_SOURCE_MAINTENANCE_ROOT',tmp_path/'maintenance'),patch.object(migration,'InstanceInventory',Inventory),patch.object(migration,'ensure_seeded'),patch.object(migration,'_run_checked',return_value=''),patch.object(migration,'_run',return_value=(0,'# configuration file /etc/nginx/nginx.conf:\ninclude sites-enabled/*;\n')),patch.object(migration,'_focused_source_drain',side_effect=AssertionError('cannot drain/report quiescent before actual503proof')):
        receipt=migration.quiesce_migration_source(cfg,selector=str(root),domains_json='["'+domain+'"]',instance_uid=uid,instance_code=code)
    assert receipt['ok'] is False and receipt['source_quiescent'] is False
    assert receipt['source_authoritative'] and not receipt['rollback_required']
    assert hidden.resolve()==original and original.read_text()==before
    assert migration.instance_maintenance(cfg,install,action='status')['active'] is True


def test_tls_probe_uses_normal_verifying_context_and_exact_domain_sni():
    import socket,ssl
    from unittest.mock import MagicMock
    raw=MagicMock()
    raw.__enter__.return_value=raw
    context=MagicMock()
    context.wrap_socket.side_effect=ssl.SSLCertVerificationError("test untrusted certificate")
    with patch.object(socket,"create_connection",return_value=raw) as connect,patch.object(ssl,"create_default_context",return_value=context) as default_context:
        result=migration._probe_source_503("selected.example.invalid","https",b"expected")
    connect.assert_called_once_with(("127.0.0.1",443),timeout=5)
    default_context.assert_called_once_with()
    context.wrap_socket.assert_called_once_with(raw,server_hostname="selected.example.invalid")
    assert result["verified"] is False and result["error"]=="source_503_probe_failed"


def test_activation_waits_for_real_http_reload_transition(tmp_path):
    import http.server, threading
    from functools import partial
    state, config, link = state_fixture(tmp_path, tls=False)
    observed = []
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_GET(self):
            observed.append(self.headers.get("Host"))
            self.send_response(200 if len(observed) == 1 else 503)
            self.end_headers()
            self.wfile.write(b"old worker" if len(observed) == 1 else migration._maintenance_page().encode())
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
    probe = partial(migration._probe_source_503, port=server.server_port)
    try:
        with patch.object(migration, "_run", return_value=(0, f"# configuration file {link}:\n" + config.read_text())), patch.object(migration, "_probe_source_503", side_effect=probe):
            proof = migration._source_activation_proof(state, readiness_timeout_sec=1)
    finally:
        server.shutdown(); worker.join(); server.server_close()
    assert proof["ok"] and proof["http_503_verified"]
    assert observed == ["selected.example.invalid"] * 2
    assert len(proof["probes"]) == 1 and proof["probes"][0]["status"] == 503


def test_activation_deadline_rejects_real_503_with_wrong_body(tmp_path):
    import http.server, threading
    from functools import partial
    state, config, link = state_fixture(tmp_path, tls=False)
    observed = []
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_GET(self):
            observed.append(self.headers.get("Host"))
            self.send_response(503); self.end_headers(); self.wfile.write(b"unrelated unavailable page")
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
    probe = partial(migration._probe_source_503, port=server.server_port)
    try:
        with patch.object(migration, "_run", return_value=(0, f"# configuration file {link}:\n" + config.read_text())), patch.object(migration, "_probe_source_503", side_effect=probe):
            proof = migration._source_activation_proof(state, readiness_timeout_sec=0.05)
    finally:
        server.shutdown(); worker.join(); server.server_close()
    assert not proof["ok"] and not proof["http_503_verified"]
    assert observed and proof["probes"][0]["status"] == 503
    assert proof["probes"][0]["verified"] is False
