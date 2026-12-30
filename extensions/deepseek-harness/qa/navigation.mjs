import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { Readable } from 'node:stream'

/** Use Harness's actual RPC decoder and owner peer. Only the HTTP listener runs in memory. */
export async function rpcFixture(ctx, sdk) {
  const routes = new Map()
  ctx.provide('webServer', {
    register(route) {
      assert.equal(route.auth, 'required')
      routes.set(route.path, route)
      return () => { routes.delete(route.path) }
    },
  })
  ctx.provide('connection:authentication', {})
  const { HostConnectionService } = await sdk('dsh-client-connection')
  const connection = new HostConnectionService(ctx, [])
  /** Replay one browser RPC using the mounted authenticated route. */
  async function read(view, params, peer = connection.browserPeer) {
    const body = { type: 'client-request', rpcId: 'test', method: 'calls', payload: { view, params } }
    const request = Object.assign(Readable.from([Buffer.from(JSON.stringify(body))]), {
      method: 'POST', url: '/code-atlas/calls', socket: { destroyed: false },
      headers: { 'content-type': 'application/json', host: 'localhost' },
    })
    const parts = []
    const response = Object.assign(new EventEmitter(), {
      writableEnded: false, writeHead(status) { assert.equal(status, 200); return this },
      write(bytes) { parts.push(Buffer.from(bytes)); return true },
      end(bytes) {
        if (bytes) this.write(bytes)
        this.writableEnded = true
      },
    })
    await routes.get('/code-atlas').handler(request, response, peer)
    return JSON.parse(Buffer.concat(parts).toString()).result
  }
  return { routes, read }
}
