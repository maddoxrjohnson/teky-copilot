// Facts mark code with backticks, as in "Spawned jobs with `posix_spawn`".
const CODE_SPAN = /`([^`]+)`/g;

/** Text and code alternate: every odd piece was inside backticks. */
export function splitCodeSpans(text: string): string[] {
  return text.split(CODE_SPAN);
}

export function plainText(text: string): string {
  return text.replace(CODE_SPAN, "$1");
}
