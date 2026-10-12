// Run under flock by bin/heavy-run: node op.mjs <op> <json-args>. Prints JSON result.
import * as q from './queue.mjs';

const [op, raw] = process.argv.slice(2);
const a = JSON.parse(raw || '{}');
let out;
switch (op) {
  case 'enqueue': q.enqueue(a.file, a); out = true; break;
  case 'admit': out = q.tryAdmit(a.file, a.id, q.readHost()); break;
  case 'release': q.release(a.file, a.id); out = true; break;
  case 'status': q.reap(a.file); out = q.status(a.file); break;
  default: console.error(`unknown op ${op}`); process.exit(2);
}
console.log(JSON.stringify(out));
