import {spawn} from "node:child_process"
import {createConnection} from "node:net"
import {dirname, join} from "node:path"
import {BoxRenderable, ScrollBoxRenderable, TextRenderable, createCliRenderer} from "@opentui/core"

const client = process.argv[2]
if (!client) process.exit(2)
const commands = dirname(client)
const helper = join(commands, "../libexec/quick-tunnel-vault-key")
const wssh = join(commands, "wssh")
const renderer = await createCliRenderer({exitOnCtrlC:false, backgroundColor:"#111214"})
const root = new BoxRenderable(renderer, {width:"100%", height:"100%", flexDirection:"column", paddingX:1})
const header = new TextRenderable(renderer, {height:1, content:"qtty  /  Quick Tunnel", fg:"#e9eef1"})
const navigation = new BoxRenderable(renderer, {height:1, flexDirection:"row", gap:2})
const status = new TextRenderable(renderer, {height:1, fg:"#a9c2c6"})
const list = new ScrollBoxRenderable(renderer, {flexGrow:1, minHeight:1, scrollX:false, scrollY:true})
const footer = new TextRenderable(renderer, {height:1, fg:"#8f9a9b"})
for (const child of [header, navigation, status, list, footer]) root.add(child)
renderer.root.add(root)

type Tab = "Sessions" | "Relay" | "Remote"
type MenuItem = {label:string, run:() => void | Promise<void>}
type Session = {action:string,label:string,name?:string,command:string[]}
type Profile = {id:string,label:string,user:string}
type RelayStatus = {ok:boolean,error?:string,state:string,mode?:string,endpoint?:string,port?:number,
  relay_key?:string,browser_url?:string,relay_settings?:Record<string,boolean>,browser_sessions?:{id:string,user:string}[]}
const tabs: Tab[] = ["Sessions", "Relay", "Remote"]
let tab: Tab = "Sessions"
let key: Buffer | undefined
let relay: RelayStatus | undefined
let local: {items:Session[],name:string} = {items:[],name:"shell"}
let profiles: Profile[] = []
let selected = 0, busy = false, closed = false
let message = ""
let subpage: {heading:string, items:MenuItem[], content?:string, qr?:boolean} | undefined
let actions: MenuItem[] = [], labels: TextRenderable[] = []
const safe = (value:string) => value.replace(/[\x00-\x1f\x7f-\x9f]/g, "")

function broker(request: Record<string, unknown>): Promise<RelayStatus> {
  return new Promise((resolve,reject) => {
    const wire = createConnection("/run/cloudflared-quick-tunnel/control.sock")
    let data = ""
    wire.setEncoding("utf8")
    wire.setTimeout(50000, () => wire.destroy(new Error("Quick Tunnel did not respond.")))
    wire.on("connect", () => wire.write(JSON.stringify(request) + "\n"))
    wire.on("error", () => reject(new Error("Quick Tunnel service is unavailable.")))
    wire.on("end", () => reject(new Error("Quick Tunnel returned an incomplete reply.")))
    wire.on("data", part => {
      data += part
      if (data.length > 65536) {
        wire.destroy(new Error("Quick Tunnel reply is too large."))
      } else if (data.includes("\n")) {
        wire.destroy()
        try {
          const response = JSON.parse(data.split("\n",1)[0]) as RelayStatus
          if (response.ok) resolve(response)
          else reject(new Error(response.error || "Quick Tunnel rejected the request."))
        } catch (_) { reject(new Error("Quick Tunnel returned an invalid reply.")) }
      }
    })
  })
}

function reply(data: string) {
  let result
  try { result = JSON.parse(data) } catch (_) { throw new Error("The qtty helper did not return a reply.") }
  if (!result.ok) throw new Error(result.error || "The qtty helper rejected the request.")
  return result.value
}

async function request(data: Record<string, unknown>) {
  const child = Bun.spawn([client,"workspace-request"], {stdin:new Blob([JSON.stringify(data)]), stdout:"pipe", stderr:"ignore"})
  const text = await new Response(child.stdout).text()
  if (await child.exited) throw new Error("The qtty helper could not start.")
  return reply(text)
}

async function suspended<T>(callback:() => Promise<T>) {
  await renderer.suspend()
  try { return await callback() }
  finally { if (!closed) await renderer.resume() }
}

async function interactive(args: string[]) {
  await suspended(async () => {
    const child = Bun.spawn(args,{stdin:"inherit",stdout:"inherit",stderr:"inherit"})
    const code = await child.exited
    if (code && code !== 130) throw new Error("The command exited with status " + code + ".")
  })
}

function vault(action: string, data: Record<string,unknown> = {}) {
  if (!key) throw new Error("Unlock the saved endpoints first.")
  return request({op:"vault",action,key:key.toString("base64"),...data})
}

async function unlock() {
  const result = await suspended(async () => {
    const child = Bun.spawn(["/usr/bin/sudo","-k","--",helper], {stdin:"inherit",stdout:"pipe",stderr:"inherit"})
    const bytes = Buffer.from(await new Response(child.stdout).arrayBuffer())
    if (await child.exited || bytes.length !== 32) throw new Error("Could not unlock saved endpoints with sudo.")
    return bytes
  })
  key = result
  try { profiles = await vault("list") }
  catch (error) { lock(); throw error }
}

function lock() {
  key?.fill(0)
  key = undefined
  profiles = []
  subpage = undefined
}

async function addProfile() {
  const profile = await suspended(async () => {
    const child = Bun.spawn([client,"workspace-capture"],{stdin:"inherit",stdout:"pipe",stderr:"inherit"})
    const text = await new Response(child.stdout).text()
    if (await child.exited) throw new Error("Endpoint entry was canceled.")
    return reply(text)
  })
  await vault("add", {profile})
  profiles = await vault("list")
  message = "Saved endpoint."
}

async function connectSaved(id: string) {
  const profile = await vault("get", {id})
  let fingerprint = ""
  let pinned: Promise<unknown> | undefined
  const code = await suspended(() => new Promise<number>((resolve,reject) => {
    const child = spawn(wssh,["--raw","--credentials-fd","3","--fingerprint-fd","4"], {
      stdio:["inherit","inherit","inherit","pipe","pipe"],
    })
    child.stdio[3]!.on("error", () => {})
    child.stdio[3]!.end(JSON.stringify(profile))
    child.stdio[4]!.on("data", (data:Buffer) => {
      if (fingerprint.length < 100) fingerprint += data.toString("ascii")
      if (!pinned && /^SHA256:[A-Za-z0-9+/]{43}$/.test(fingerprint) && fingerprint !== profile.host_key) {
        pinned = vault("pin", {id,host_key:fingerprint}).catch(error => error)
      }
    })
    child.once("error", reject)
    child.once("close", result => resolve(result ?? 130))
  }))
  const result = await pinned
  if (result instanceof Error) throw result
  if (code && code !== 130) throw new Error("The remote connection ended with status " + code + ".")
}

async function changeRelay(action:string, options:Record<string, unknown> = {}) {
  relay = await broker({action,...options})
}

function confirm(heading: string, label: string, run: MenuItem["run"]) {
  subpage = {heading,items:[{label:"Cancel",run:back},{label,run:async () => { await run(); back() }}]}
  selected = 0
}

function back() { subpage = undefined; selected = 0 }

async function showRelay(qr: boolean) {
  relay = await broker({action:"status"})
  const address = relay?.relay_key
  if (!address) throw new Error("Start Relay terminal to see the key.")
  subpage = {heading:qr ? "Relay key QR" : "Relay key", content:qr ? await request({op:"qr",key:address}) : address,
    qr, items:[{label:"Back",run:back}]}
  selected = 0
}

async function copyRelay(value?:string) {
  if (!value) throw new Error("Start the tunnel to get its endpoint.")
  // OSC 52 lets the terminal emulator decide whether to accept the clipboard write.
  process.stdout.write("\x1b]52;c;" + Buffer.from(value).toString("base64") + "\x07")
  message = "Sent to terminal clipboard."
}

function sessionActions(): MenuItem[] {
  const items = local.items.flatMap((item): MenuItem[] => {
    if (item.action === "attach") return [{label:safe(item.label),run:() => interactive([client,"attach",item.name!])}]
    if (item.action === "host") return [{label:safe(item.label),run:() => interactive(item.command)}]
    if (item.action === "shell") return [{label:"Open a plain shell",run:() => interactive([client,"shell"])}]
    return []
  })
  return [{label:"New local session",run:() => interactive([client,"new",local.name])}, ...items, {
    label:"End a local session…",run:() => {
      subpage = {heading:"End a local session", items:[...local.items.filter(item => item.action === "attach").map(item => ({
        label:safe(item.label),run:() => confirm("End " + item.name + " and its programs?", "End session",
          () => interactive([client,"kill",item.name!])),
      })),{label:"Back",run:back}]}
      selected = 0
    },
  }]
}

function relayActions(): MenuItem[] {
  const preferences = relay?.relay_settings || {}
  const choice = (key:string,label:string) => ({label:`${preferences[key] ? "[on]" : "[off]"} ${label}`,
    run:() => changeRelay("relay-settings",{key,enabled:!preferences[key]})})
  const items: MenuItem[] = [
    {label:"Show Relay key",run:() => showRelay(false)},
    {label:"Show Relay key QR",run:() => showRelay(true)},
    {label:relay?.relay_key ? "Copy Relay key" : "Copy tunnel endpoint",run:async () => {
      relay = await broker({action:"status"})
      await copyRelay(relay.relay_key || relay.endpoint)
    }},
    {label:"Copy browser terminal link",run:async () => {
      relay = await broker({action:"status"})
      await copyRelay(relay.browser_url)
    }},
    {label:"Start Relay terminal",run:() => changeRelay("start",{mode:"relay-tty"})},
    {label:"Cycle Relay address…",run:() => confirm("Replace the Relay key and disconnect its current connections?",
      "Cycle address",() => changeRelay("cycle",{mode:"relay-tty"}))},
    {label:"Start or cycle browser terminal",run:() => changeRelay("cycle",{mode:"browser-tty"})},
    {label:"Start or cycle SSH tunnel (22)",run:() => changeRelay("cycle",{port:22})},
    {label:"Forward another TCP port…",run:async () => {
      const port = await suspended(async () => {
        const child = Bun.spawn([client,"workspace-port"],{stdin:"inherit",stdout:"pipe",stderr:"inherit"})
        return reply(await new Response(child.stdout).text())
      })
      await changeRelay("cycle",{port})
    }},
    {label:"Stop tunnel",run:() => changeRelay("stop")},
    choice("start_at_boot","Start Relay at system startup"),
    choice("restart_after_update","Restart Relay after updates"),
    {label:"Check for and install updates",run:() => interactive(["/usr/bin/sudo","--","/usr/bin/systemctl","start",
      "cloudflared-quick-tunnel-auto-update.service"])},
  ]
  for (const session of relay?.browser_sessions ?? []) items.push({label:"End browser session " + safe(session.user),
    run:() => confirm("Disconnect this browser session?", "End browser session", () => changeRelay("end-session",{id:session.id}))})
  return items
}

function remoteActions(): MenuItem[] {
  const once = {label:"Connect with a Relay key",run:() => interactive([wssh,"--raw"])}
  if (!key) return [once,{label:"Unlock saved endpoints with sudo",run:unlock}]
  return [once, {label:"Save a remote endpoint",run:addProfile}, ...profiles.map(profile => ({
    label:safe(profile.label + "  /  " + profile.user), run:() => {
      subpage = {heading:safe(profile.label),items:[{label:"Connect",run:() => connectSaved(profile.id)},
        {label:"Remove saved endpoint…",run:() => confirm("Remove " + safe(profile.label) + " from this vault?", "Remove endpoint", async () => {
          await vault("remove",{id:profile.id}); profiles = await vault("list")
        })}, {label:"Back",run:back}]}
      selected = 0
    },
  })),{label:"Lock saved endpoints",run:lock}]
}

function render() {
  for (const item of list.getChildren()) item.destroyRecursively()
  for (const item of navigation.getChildren()) item.destroyRecursively()
  for (const [index, item] of tabs.entries()) navigation.add(new TextRenderable(renderer, {height:1,
    content:` F${index+1} ${item} `, fg:item === tab ? "#ffffff" : "#a4aeb0", bg:item === tab ? "#304044" : "#161819",
    onMouseDown:event => { if (event.button === 0) void switchTab(item) },
  }))
  status.content = safe(message || subpage?.heading || (tab === "Relay" ? `${relay?.state || "Service unavailable"}${relay?.mode ? "  /  " + relay.mode : ""}`
    : tab === "Remote" ? (key ? "Vault unlocked" : "Vault locked") : "Local sessions"))
  if (subpage?.content) list.add(new TextRenderable(renderer, {content:subpage.content,
    fg:subpage.qr ? "#000000" : "#eff8fa", bg:subpage.qr ? "#ffffff" : undefined,
    width:subpage.qr ? subpage.content.split("\n")[0].length : "100%", wrapMode:subpage.qr ? "none" : "char"}))
  actions = subpage?.items || (tab === "Sessions" ? sessionActions() : tab === "Relay" ? relayActions() : remoteActions())
  selected = Math.min(selected, actions.length - 1)
  labels = actions.map((item,index) => {
    const label = new TextRenderable(renderer, {width:"100%",height:1,wrapMode:"none", fg:"#e9eef1",
      onMouseDown:event => { if (event.button === 0) { selected = index; void choose() } },
    })
    list.add(label)
    return label
  })
  highlight()
  footer.content = busy ? "Working…" : " ↑↓ Move   Enter Open   Tab Sections   R Refresh   Esc Back   Q Quit"
}

function highlight() {
  for (const [index,label] of labels.entries()) {
    label.content = (selected === index ? " › " : "   ") + actions[index].label
    label.bg = selected === index ? "#304044" : "#111214"
  }
  if (!subpage?.content && selected < list.scrollTop) list.scrollTop = selected
  if (!subpage?.content && selected >= list.scrollTop + Math.max(1,list.height)) list.scrollTop = selected - list.height + 1
}

async function refresh() {
  if (tab === "Sessions") local = await request({op:"sessions"})
  if (tab === "Relay") relay = await broker({action:"relay-settings"})
  if (tab === "Remote" && key) profiles = await vault("list")
}

async function perform(callback:() => void | Promise<void>) {
  if (busy) return
  busy = true
  footer.content = "Working…"
  message = ""
  try { await callback() }
  catch (error) { message = error instanceof Error ? error.message : "Could not complete that action." }
  finally { busy = false; if (!closed) render() }
}

function choose() {
  return perform(async () => {
    await actions[selected]?.run()
    if (tab === "Sessions" && !subpage) await refresh()
  })
}

function switchTab(next: Tab) {
  return perform(async () => { back(); tab = next; await refresh() })
}

function quit() {
  closed = true
  lock()
  renderer.destroy()
}

process.on("SIGINT", () => { if (!busy) quit() })
renderer.keyInput.on("keypress", event => {
  if (busy) return
  if (event.name === "escape" && subpage) { back(); render(); return }
  if (event.name === "q" || event.name === "escape" || (event.name === "c" && event.ctrl)) { quit(); return }
  if (event.name === "return" || event.name === "enter") { void choose(); return }
  if (event.name === "r") { void perform(refresh); return }
  if (event.name === "tab") { void switchTab(tabs[(tabs.indexOf(tab) + (event.shift ? 2 : 1)) % tabs.length]); return }
  if (/^f[1-3]$/.test(event.name)) { void switchTab(tabs[Number(event.name[1]) - 1]); return }
  if (["up","down","j","k"].includes(event.name)) {
    selected = (selected + (["up","k"].includes(event.name) ? -1 : 1) + actions.length) % actions.length
    highlight()
  }
})
render()
await perform(refresh)
