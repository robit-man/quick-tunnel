if (process.argv[2] === "--qtty-workspace") {
  process.argv.splice(2, 1)
  await import("./qtty")
} else {
  await import("./wssh")
}
