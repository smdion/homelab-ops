#!/usr/bin/env python3
"""pikvm_relay — one VNC port per PiKVM source, so a Guacamole entry can open a machine instead of "whatever is selected".

Runs in the pikvm-relay container (apps stack). On a connection it presses the source's button on PiKVM, waits until that
is done, then passes the VNC stream through. A port without a button only passes through (the source selected now).
PiKVM has one picture: switching for one viewer switches it for everyone who has it open.

Every connection to a source port switches PiKVM, so no port is published: only containers on the same Docker network
(Guacamole) reach them, and the health check has a port of its own.

Env: PIKVM_HOST, PIKVM_VNC_PORT (default 5900), PIKVM_API (default https://<host>/api), HEALTH_PORT (default 8000),
SOURCES ("5900= 5901=defiance_button ..."). Standard library only (runs on the stock python image).
"""
import asyncio
import os
import ssl
import sys
import urllib.parse
import urllib.request

SWITCH_TIMEOUT = 20
CONNECT_TIMEOUT = 10


def parse_sources(text):
    """'5900= 5901=defiance_button' -> {5900: '', 5901: 'defiance_button'}"""
    return {int(port): button for port, button in (item.split('=', 1) for item in text.split())}


def press(api, button):
    """Press a button and wait until PiKVM has done it. Raises OSError when it did not."""
    context = ssl.create_default_context()
    context.check_hostname = False          # PiKVM's own certificate is self-signed
    context.verify_mode = ssl.CERT_NONE
    query = urllib.parse.urlencode({'channel': button, 'wait': 'true'})
    request = urllib.request.Request('%s/gpio/pulse?%s' % (api, query), data=b'', method='POST')
    with urllib.request.urlopen(request, timeout=SWITCH_TIMEOUT, context=context) as answer:
        answer.read()


async def pump(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()


class Relay:
    def __init__(self, host, vnc_port, api):
        self.host, self.vnc_port, self.api = host, vnc_port, api
        self.switching = asyncio.Lock()     # two presses at once would mix up the two switches

    async def handle(self, button, reader, writer):
        try:
            if button:
                async with self.switching:
                    await asyncio.to_thread(press, self.api, button)
                print('switched: %s' % button, flush=True)
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.vnc_port), CONNECT_TIMEOUT)
        except (OSError, asyncio.TimeoutError) as error:
            # Closed without a picture: Guacamole shows an error instead of the wrong machine.
            print('no connection for %s: %s' % (button or 'the current source', error or 'timeout'),
                  file=sys.stderr, flush=True)
            writer.close()
            return
        await asyncio.gather(pump(reader, up_writer), pump(up_reader, writer))

    async def listen(self, port, button, bind=None):
        return await asyncio.start_server(lambda r, w: self.handle(button, r, w), bind, port)


async def healthy(_reader, writer):
    writer.close()


async def main():
    host = os.environ['PIKVM_HOST']
    relay = Relay(host, int(os.environ.get('PIKVM_VNC_PORT', '5900')),
                  os.environ.get('PIKVM_API', 'https://%s/api' % host))
    sources = parse_sources(os.environ['SOURCES'])
    servers = [await relay.listen(port, button) for port, button in sources.items()]
    servers.append(await asyncio.start_server(healthy, None, int(os.environ.get('HEALTH_PORT', '8000'))))
    print('ready: %d ports' % len(sources), flush=True)
    await asyncio.gather(*(server.serve_forever() for server in servers))


if __name__ == '__main__':
    asyncio.run(main())
