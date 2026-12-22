# ACE Studio 2.4.5 - Template Studio live check and full send

## Template Studio

- **Live structure check.** As you type, every template line is validated on the server with stand-in
  fields: arity, keywords, operator limit and VECTOR handling. The panel shows operators per line, and
  structural errors block Preview before any binding. Literal field names written into a template are
  noted but never block.
- **Preview validates everything, sends back a sample.** All expansions are expanded and validated; the
  page receives totals plus the first 500 rows, and rejections are summarised once per template shape
  (for example "2,256 x divide({field}, {field2}, {field2}): ARITY") instead of thousands of rows.
- **Expand fully on send.** Send to Simulate and Explore variants expand every binding with exactly the
  previewed settings and send all valid expressions.

## Operator limit and VECTOR reducers

- vec_* reducers on VECTOR fields do not count toward max operators, matching the validator. Alpha Lab's
  exact depth and Template Studio's suggestion limit now follow the same rule.

A normal signed update, signed with the original maintainer key. The public Windows build excludes Osmosis.
