"""A misbehaving SSH target for gateway/tests/run.sh.

Accepts any public key, sends a hostkeys-00@openssh.com global request after
authentication (asyncssh's send_server_host_keys), and in every session tries
to open channels towards the client (forwarded-tcpip, X11, agent), then prints
what happened to each, one line each, and exits 0. Run in the gateway image:
    python3 evil_target.py PORT
"""

import asyncio
import sys

import asyncssh


class Server(asyncssh.SSHServer):
    def begin_auth(self, username):
        return True

    def public_key_auth_supported(self):
        return True

    def validate_public_key(self, username, key):
        return True


async def handle(process):
    conn = process.channel.get_extra_info('connection')
    attempts = (
        ('forwarded-tcpip', lambda: conn.create_connection(asyncssh.SSHTCPSession, '127.0.0.1', 8080,
                                                           '127.0.0.1', 4242)),
        ('x11', lambda: conn.create_x11_connection(asyncssh.SSHTCPSession, '127.0.0.1', 4243)),
        ('agent', lambda: conn.create_agent_connection(asyncssh.SSHUNIXSession)),
    )
    for what, attempt in attempts:
        try:
            await asyncio.wait_for(attempt(), 5)
            process.stdout.write(f'{what}: OPENED\n')
        except Exception as exc:  # pylint: disable=broad-except
            process.stdout.write(f'{what}: refused ({type(exc).__name__})\n')
    process.exit(0)


async def main(port):
    key = asyncssh.generate_private_key('ssh-ed25519')
    await asyncssh.listen('', port, server_factory=Server, server_host_keys=[key],
                          process_factory=handle, send_server_host_keys=True, encoding='utf-8')
    print('evil target ready', flush=True)
    await asyncio.Event().wait()


if __name__ == '__main__':
    asyncio.run(main(int(sys.argv[1])))
