// Regenerates the typed /api/v1 client types from the backend OpenAPI document.
//
//   npm run gen:api
//
// 1. Runs create_app().openapi() in the backend and writes frontend/openapi.json.
// 2. Runs openapi-typescript to write src/api/schema.d.ts.
// Both files are committed, so the build needs no Python. Set OCM_PYTHON to pick the
// interpreter; the default is the repository's .venv, then `python` on PATH.
import { execFileSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const frontend = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const repo = path.resolve(frontend, '..');
const backend = path.join(repo, 'backend');
const specFile = path.join(frontend, 'openapi.json');
const typesFile = path.join(frontend, 'src', 'api', 'schema.d.ts');

function python() {
  if (process.env.OCM_PYTHON) return process.env.OCM_PYTHON;
  const venv =
    process.platform === 'win32'
      ? path.join(repo, '.venv', 'Scripts', 'python.exe')
      : path.join(repo, '.venv', 'bin', 'python');
  return existsSync(venv) ? venv : 'python';
}

const dump = [
  'import json, sys',
  'from ocm.main import create_app',
  'doc = create_app().openapi()',
  'with open(sys.argv[1], "w", encoding="utf-8", newline="\\n") as f:',
  '    json.dump(doc, f, indent=2, sort_keys=True)',
  '    f.write("\\n")',
].join('\n');

execFileSync(python(), ['-c', dump, specFile], { cwd: backend, stdio: 'inherit' });
execFileSync(
  process.execPath,
  [path.join(frontend, 'node_modules', 'openapi-typescript', 'bin', 'cli.js'), specFile, '-o', typesFile],
  { cwd: frontend, stdio: 'inherit' },
);
