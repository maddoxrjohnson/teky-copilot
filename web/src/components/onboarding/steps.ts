export const STEPS = [
  "Your resume",
  "Check what Teky read",
  "Add detail per role",
  "A few questions",
  "What you’re looking for",
  "Gmail",
  "Browser extension",
  "Done",
];

/** Step numbers by name, so adding a step doesn't mean renumbering every caller. */
export const STEP = {
  resume: 1,
  review: 2,
  roles: 3,
  profile: 4,
  preferences: 5,
  gmail: 6,
  extension: 7,
  done: 8,
} as const;
