import assert from 'node:assert/strict';
import { readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import ts from 'typescript';

const [out] = process.argv.slice(2);
const normalize = (filename, text) => {
  const tree = ts.createSourceFile(filename, text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
  assert.deepEqual(tree.parseDiagnostics, []);
  const transformed = ts.transform(tree, [context => {
    function visit(node) {
      const nested = ts.visitEachChild(node, visit, context);
      // JSON object property order has no effect on the REST contract. Tuple and array order stay intact.
      if (!ts.isTypeLiteralNode(nested)) return nested;
      const named = nested.members.filter(ts.isPropertySignature);
      const other = nested.members.filter(member => !ts.isPropertySignature(member));
      const members = [...named.sort((a, b) => a.name.getText(tree).localeCompare(b.name.getText(tree))), ...other];
      return ts.factory.updateTypeLiteralNode(nested, members);
    }
    return visit;
  }]);
  try {
    return ts.createPrinter({ removeComments: true, newLine: ts.NewLineKind.LineFeed }).printFile(transformed.transformed[0]);
  } finally { transformed.dispose(); }
};
const name = 'api.generated.ts';
const expected = await readFile(new URL('../src/lib/' + name, import.meta.url), 'utf8');
const generated = await readFile(join(out, name), 'utf8');
const contract = join(out, 'contract.json');
const report = JSON.parse(await readFile(contract, 'utf8'));
report.matches = normalize(name, expected) === normalize(name, generated);
report.paths = generated.split(/\r?\n/).filter(line => /^  "\//.test(line)).length;
await writeFile(contract, JSON.stringify(report, null, 2));
assert.ok(report.matches, 'Generated REST paths or types differ from the recorded contract');
assert.equal(report.network_attempts, 0);
