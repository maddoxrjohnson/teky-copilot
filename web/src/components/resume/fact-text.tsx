import { splitCodeSpans } from "@/lib/code-spans";

export function FactText({ text }: { text: string }) {
  return (
    <>
      {splitCodeSpans(text).map((piece, index) =>
        index % 2 ? (
          <code key={index} className="bg-muted rounded px-1 font-mono text-[0.9em]">
            {piece}
          </code>
        ) : (
          piece
        ),
      )}
    </>
  );
}
