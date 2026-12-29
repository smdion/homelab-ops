"""files/pikvm/pikvm_relay.py against a stand-in PiKVM: an API that notes the presses and a VNC server that greets."""
import asyncio
import importlib.util
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('pikvm_relay', ROOT / 'files/pikvm/pikvm_relay.py')
relay = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(relay)


@pytest.fixture
def api():
    """A PiKVM API; .events lists what happened, .status is what it answers."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            server.events.append(self.path)
            self.send_response(server.status)
            self.end_headers()

        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.events, server.status = [], 200
    Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


def talk(api, button, vnc_up=True):
    """Connect to a relay port, send 'hello'; returns what came back."""
    async def scenario():
        async def vnc(reader, writer):
            api.events.append('vnc')
            writer.write(b'RFB 003.008\n')
            writer.write(await reader.read(5))
            await writer.drain()
            writer.close()
        server = await asyncio.start_server(vnc, '127.0.0.1', 0)
        vnc_port = server.sockets[0].getsockname()[1]
        if not vnc_up:
            server.close()
        front = await relay.Relay('127.0.0.1', vnc_port, 'http://127.0.0.1:%d/api' % api.server_port).listen(
            0, button, '127.0.0.1')
        reader, writer = await asyncio.open_connection('127.0.0.1', front.sockets[0].getsockname()[1])
        writer.write(b'hello')
        got = await asyncio.wait_for(reader.read(), 10)
        writer.close()
        front.close()
        server.close()
        return got
    return asyncio.run(scenario())


def test_a_source_port_switches_first_then_shows_the_picture(api):
    assert talk(api, 'sentinel_button') == b'RFB 003.008\nhello'
    assert api.events == ['/api/gpio/pulse?channel=sentinel_button&wait=true', 'vnc']


def test_the_current_source_port_presses_nothing(api):
    assert talk(api, '') == b'RFB 003.008\nhello'
    assert api.events == ['vnc']


def test_no_picture_when_the_switch_failed(api):
    """The wrong machine must never show under a source's name."""
    api.status = 503
    assert talk(api, 'sentinel_button') == b''
    assert 'vnc' not in api.events


def test_the_connection_closes_when_the_vnc_server_is_off(api):
    assert talk(api, '', vnc_up=False) == b''


def test_sources_are_read_from_the_environment():
    assert relay.parse_sources('5900= 5901=defiance_button') == {5900: '', 5901: 'defiance_button'}
