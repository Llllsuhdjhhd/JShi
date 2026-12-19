"""Optional second phone listener, managed from the loopback desktop page."""
import asyncio
import ipaddress
import logging
import ssl

from aiohttp import web

from .phone_tls import local_certificate


def install_remote_phone(desktop, config, root, make_app):
    preference = root / 'remote-ip'
    runner = None
    address = ''
    error = ''
    lock = asyncio.Lock()

    async def start(ip):
        nonlocal runner, address
        parsed = ipaddress.IPv4Address(ip)
        if parsed not in ipaddress.ip_network('100.64.0.0/10') or ip == config.host:
            raise ValueError('请填写这台电脑独立的 Tailscale IPv4 地址')
        cert, key, _ = await asyncio.to_thread(local_certificate, root/'remote', ip, issuer_name='JShi Phone Remote CA')
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        candidate = web.AppRunner(make_app(), shutdown_timeout=5)
        await candidate.setup()
        try:
            await web.TCPSite(candidate, ip, config.port, ssl_context=context).start()
        except BaseException:
            await candidate.cleanup()
            raise
        address, runner = ip, candidate

    async def stop():
        nonlocal runner
        if runner is not None:
            await runner.cleanup()
            runner = None

    async def serve(app):
        nonlocal address, error
        try:
            if preference.exists():
                address = preference.read_text().strip()
                if address:
                    await start(address)
        except (OSError, ValueError) as exc:
            error = f'请检查电脑的 Tailscale 连接后重试。{exc}'
            logging.getLogger(__name__).warning('外出手机入口未启动：%s', exc)
        try:
            yield
        finally:
            async with lock:
                await stop()

    def state():
        return web.json_response({'address':address, 'url':f'https://{address}:{config.port}/' if runner else '',
                                  'error':error}, headers={'Cache-Control':'no-store'})

    async def settings(request):
        nonlocal address, error
        if request.url.host not in {'127.0.0.1', '::1', 'localhost'}:
            raise web.HTTPForbidden(text='请使用本机交谈页')
        if request.method == 'GET':
            return state()
        if request.headers.get('Origin') != f'{request.scheme}://{request.host}':
            raise web.HTTPForbidden(text='需要从本机交谈页设置')
        if request.content_length is None or request.content_length > 64:
            raise web.HTTPBadRequest(text='请填写有效的 IPv4 地址')
        ip = (await request.text()).strip()
        async with lock:
            try:
                if runner and ip == address:
                    return state()
                if ip and runner:
                    raise ValueError('请先关闭当前外出入口，再更换地址')
                if ip:
                    await start(ip)
                    try:
                        tmp = preference.with_suffix('.tmp')
                        tmp.write_text(ip)
                        tmp.replace(preference)
                    except OSError:
                        await stop()
                        raise
                else:
                    preference.unlink(missing_ok=True)
                    await stop()
                address, error = ip, ''
            except (OSError, ValueError) as exc:
                raise web.HTTPBadRequest(text=f'请核对本机的 Tailscale IPv4 地址和连接。{exc}') from exc
            return state()

    async def certificate(request):
        if runner is None:
            raise web.HTTPNotFound()
        return web.FileResponse(root / 'remote' / address / 'iphone-ca.cer',
                                headers={'Content-Disposition':'attachment; filename="jshi-remote-ca.cer"'})

    desktop.cleanup_ctx.append(serve)
    desktop.router.add_get('/api/phone-remote', settings)
    desktop.router.add_post('/api/phone-remote', settings)
    desktop.router.add_get('/phone-remote-ca.cer', certificate)
