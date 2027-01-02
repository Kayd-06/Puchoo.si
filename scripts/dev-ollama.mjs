import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";

const ssdLauncher = fileURLToPath(new URL("../.pucho/ollama/ollama-ssd", import.meta.url));
const binary = process.env.PUCHOO_OLLAMA_BIN?.trim() || (existsSync(ssdLauncher) ? ssdLauncher : "ollama");
const args = process.argv.slice(2);
const ollama = spawn(binary, args.length ? args : ["serve"], { stdio: "inherit" });

ollama.on("error", (error) => {
  console.error(
    error.code === "ENOENT"
      ? "Ollama was not found. Install Ollama or set PUCHOO_OLLAMA_BIN to its executable."
      : "Ollama could not start. Check the executable and its permissions.",
  );
  process.exitCode = 1;
});
ollama.on("exit", (code, signal) => {
  process.exitCode = code ?? (signal === "SIGINT" ? 130 : 1);
});
