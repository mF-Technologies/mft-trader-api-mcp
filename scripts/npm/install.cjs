#!/usr/bin/env node

const { spawnSync } = require("node:child_process");
const { signals } = require("node:os").constants;
const { join } = require("node:path");

function main() {
  let command;
  let args;
  if (process.platform === "win32") {
    command = join(
      process.env.SystemRoot || "C:\\Windows",
      "System32", "WindowsPowerShell", "v1.0", "powershell.exe",
    );
    args = [
      "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", join(__dirname, "install.ps1"),
    ];
  } else if (process.platform === "linux") {
    command = "/bin/sh";
    args = [join(__dirname, "install.sh")];
  } else {
    console.error("Trader API MCP setup supports Windows and Linux.");
    return 1;
  }

  const result = spawnSync(command, [...args, ...process.argv.slice(2)], { stdio: "inherit" });
  if (result.error) {
    console.error(`Could not start Trader API MCP setup. ${result.error.message}`);
    return 1;
  }
  return result.status ?? (result.signal ? 128 + signals[result.signal] : 1);
}

process.exitCode = main();
