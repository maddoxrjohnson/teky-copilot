export type Segment = { text: string; changed: boolean };

/**
 * Word-level diff of two short strings by longest common subsequence, as one list of segments
 * per side. Each word keeps its trailing whitespace, so joining a side gives back its string.
 */
export function diffWords(before: string, after: string) {
  const a = words(before);
  const b = words(after);
  const same = (i: number, j: number) => a[i].trimEnd() === b[j].trimEnd();
  // common[i][j]: length of the longest common subsequence of a[i:] and b[j:]
  const common = Array.from({ length: a.length + 1 }, () =>
    new Array<number>(b.length + 1).fill(0),
  );
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      common[i][j] = same(i, j)
        ? common[i + 1][j + 1] + 1
        : Math.max(common[i + 1][j], common[i][j + 1]);
    }
  }

  const sides = { before: [] as Segment[], after: [] as Segment[] };
  const push = (side: Segment[], text: string, changed: boolean) => {
    const last = side.at(-1);
    if (last?.changed === changed) last.text += text;
    else side.push({ text, changed });
  };
  let i = 0;
  let j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && same(i, j)) {
      push(sides.before, a[i++], false);
      push(sides.after, b[j++], false);
    } else if (j >= b.length || (i < a.length && common[i + 1][j] >= common[i][j + 1])) {
      push(sides.before, a[i++], true);
    } else {
      push(sides.after, b[j++], true);
    }
  }
  return sides;
}

function words(text: string) {
  return text.match(/^\s+|\S+\s*/g) ?? [];
}
