import {existsSync, mkdtempSync, rmSync} from "node:fs"
import {createConnection} from "node:net"
import {tmpdir} from "node:os"
import {join} from "node:path"
import {BoxRenderable, EmbeddedTerminalRenderable, InputRenderable, TextRenderable, createCliRenderer} from "@opentui/core"

const [client, destination = "", preferredUser = ""] = process.argv.slice(2)
if (!client) {
  console.error("Usage: wssh-ui CLIENT [DESTINATION] [USER]")
  process.exit(2)
}

const renderer = await createCliRenderer({exitOnCtrlC:false, backgroundColor:"#151515"})
const workspace = new BoxRenderable(renderer, {width:"100%", height:"100%", flexDirection:"column"})
const tabsBar = new TextRenderable(renderer, {height:1, fg:"#e0e0e0", bg:"#282828"})
const flexible = {flexGrow:1, flexShrink:1, flexBasis:0, minWidth:1, minHeight:1, alignSelf:"stretch" as const}
const body = new BoxRenderable(renderer, {...flexible, width:"100%", flexDirection:"column"})
const controls = new TextRenderable(renderer, {
  height:1, fg:"#bdbdbd", content:"F2 Tab  F3 Split right  F4 Split down  F5 Upload  F6 Pane  F7 Next tab  F8 Close  F10 Exit",
})
const uploadBox = new BoxRenderable(renderer, {height:2, flexDirection:"column", visible:false})
const uploadStatus = new TextRenderable(renderer, {height:1, fg:"#dddddd"})
const uploadInput = new InputRenderable(renderer, {width:"100%", maxLength:4096, placeholder:"Drop or paste a local file path"})
const socketDirectory = mkdtempSync(join(tmpdir(), "wssh-"))
uploadBox.add(uploadStatus)
uploadBox.add(uploadInput)
renderer.root.add(workspace)
workspace.add(tabsBar)
workspace.add(body)
workspace.add(uploadBox)
workspace.add(controls)

type Pane = {
  box: BoxRenderable,
  title: TextRenderable,
  terminal: EmbeddedTerminalRenderable,
  process: ReturnType<typeof Bun.spawn>,
  socket: string,
  closed: boolean,
}
type Tab = {box: BoxRenderable, panes: Pane[], active: Pane}
const tabs: Tab[] = []
let tab: Tab
let closing = false
let paneNumber = 0
let uploadTarget: Pane | undefined
let uploading = false
const user = preferredUser || "SSH"

function createPane(target: string): Pane {
  const box = new BoxRenderable(renderer, {...flexible, flexDirection:"column"})
  const title = new TextRenderable(renderer, {height:1, content:user, fg:"#dddddd"})
  const terminal = new EmbeddedTerminalRenderable(renderer, {
    width:"100%", flexGrow:1, minWidth:1, minHeight:1, cols:80, rows:24, maxScrollback:1024 * 1024,
  })
  box.add(title)
  box.add(terminal)
  const socket = join(socketDirectory, String(++paneNumber))
  const process = Bun.spawn([client, "--raw", "--upload-socket", socket,
    ...(preferredUser ? ["-l", preferredUser] : []), ...(target ? [target] : [])], {
    env:{...Bun.env, TERM:"xterm-256color", COLORTERM:"truecolor"},
    terminal:{cols:80, rows:24, data:(_, bytes) => terminal.write(bytes)},
  })
  const pane = {box, title, terminal, process, socket, closed:false}
  terminal.onData = bytes => {
    if (!process.terminal.closed) process.terminal.write(bytes)
  }
  terminal.onTerminalResize = (cols, rows) => {
    if (!process.terminal.closed) process.terminal.resize(cols, rows)
  }
  void process.exited.then(code => {
    process.terminal.close()
    if (!pane.closed) title.content = code === 0 ? user + " · Closed" : user + " · Disconnected"
  })
  return pane
}

function selectTab(next: Tab) {
  if (tab && tab !== next && tab.box.parent === body) body.remove(tab.box)
  if (tab !== next) body.add(next.box)
  tab = next
  focusPane(next.active)
}

function focusPane(pane: Pane) {
  tab.active.title.bg = "#202020"
  tab.active = pane
  pane.title.bg = "#363636"
  pane.terminal.focus()
  tabsBar.content = tabs.map((item, index) => item === tab
    ? "  [" + (index + 1) + " " + user + "]  " : "  " + (index + 1) + " " + user + "  ").join("")
}

function addTab(target = "") {
  const box = new BoxRenderable(renderer, {...flexible, flexDirection:"column"})
  const pane = createPane(target)
  pane.terminal.on("focused", () => {
    if (tab?.panes.includes(pane) && tab.active !== pane) focusPane(pane)
  })
  box.add(pane.box)
  const next = {box, panes:[pane], active:pane}
  tabs.push(next)
  selectTab(next)
}

function split(direction: "row" | "column") {
  const current = tab.active
  const parent = current.box.parent!
  const index = parent.getChildren().indexOf(current.box)
  const pane = createPane("")
  pane.terminal.on("focused", () => {
    if (tab?.panes.includes(pane) && tab.active !== pane) focusPane(pane)
  })
  const branch = new BoxRenderable(renderer, {...flexible, flexDirection:direction})
  parent.remove(current.box)
  parent.add(branch, index)
  branch.add(current.box)
  branch.add(pane.box)
  tab.panes.push(pane)
  focusPane(pane)
}

function stopPane(pane: Pane) {
  pane.closed = true
  if (!pane.process.terminal.closed) {
    pane.process.kill("SIGTERM")
    pane.process.terminal.close()
  }
  pane.box.destroyRecursively()
}

function closePane() {
  const pane = tab.active
  const index = tab.panes.indexOf(pane)
  tab.panes.splice(index, 1)
  let parent = pane.box.parent
  stopPane(pane)
  while (parent && parent !== tab.box && parent.getChildrenCount() === 0) {
    const empty = parent
    parent = empty.parent
    empty.destroyRecursively()
  }
  if (tab.panes.length) {
    focusPane(tab.panes[Math.min(index, tab.panes.length - 1)])
  } else {
    const active = tabs.indexOf(tab)
    tabs.splice(active, 1)
    tab.box.destroyRecursively()
    if (tabs.length) selectTab(tabs[Math.min(active, tabs.length - 1)])
    else quit()
  }
}

function quit() {
  if (closing) return
  closing = true
  for (const item of tabs) for (const pane of item.panes) stopPane(pane)
  rmSync(socketDirectory, {recursive:true, force:true})
  renderer.destroy()
}

function startUpload() {
  uploadTarget = tab.active
  uploadTarget.box.borderColor = "#8b8b8b"
  uploadTarget.box.border = true
  uploadStatus.content = existsSync(uploadTarget.socket) ? "Upload to outlined pane · Enter to send · Esc to close"
    : "Sign in to the outlined pane before uploading · Esc to close"
  uploadBox.visible = true
  uploadInput.value = ""
  uploadInput.focus()
}

function closeUpload() {
  if (!uploadTarget || uploading) return
  uploadTarget.box.border = false
  uploadTarget = undefined
  uploadInput.value = ""
  uploadBox.visible = false
  focusPane(tab.active)
}

uploadInput.on("enter", () => {
  const pane = uploadTarget
  const path = uploadInput.value.trim()
  if (!pane || uploading || !path) return
  if (!existsSync(pane.socket)) {
    uploadStatus.content = "Sign in to the outlined pane before uploading · Esc to close"
    return
  }
  uploading = true
  uploadStatus.content = "Uploading to outlined pane…"
  const connection = createConnection(pane.socket)
  let reply = ""
  connection.setEncoding("utf8")
  connection.on("connect", () => connection.write(JSON.stringify(path) + "\n"))
  connection.on("data", chunk => { reply += chunk })
  connection.on("error", () => {
    uploadStatus.content = "The pane disconnected during upload · Esc to close"
  })
  connection.on("close", hadError => {
    uploading = false
    if (hadError) return
    try {
      const result = JSON.parse(reply)
      const detail = (result.error || ("Uploaded " + result.name)).replace(/[\x00-\x1f\x7f]/g, "").slice(0, 180)
      uploadStatus.content = detail + " · Esc to close"
      if (!result.error) uploadInput.value = ""
    } catch {
      uploadStatus.content = "The upload was interrupted · Esc to close"
    }
  })
})

renderer.keyInput.on("keypress", key => {
  if (uploadTarget && key.name !== "f10" && key.name !== "escape") return
  const actions: Record<string, () => void> = {
    f2: () => addTab(),
    f3: () => split("row"),
    f4: () => split("column"),
    f5: startUpload,
    f6: () => focusPane(tab.panes[(tab.panes.indexOf(tab.active) + 1) % tab.panes.length]),
    f7: () => selectTab(tabs[(tabs.indexOf(tab) + 1) % tabs.length]),
    f8: closePane,
    f10: quit,
  }
  const action = uploadTarget && key.name === "escape" ? closeUpload : actions[key.name]
  if (action) {
    key.preventDefault()
    key.stopPropagation()
    action()
  }
})

renderer.on("destroy", quit)
addTab(destination)
