import type { components, paths } from "./schema";

type Schemas = components["schemas"];

export type Health = Schemas["Health"];
export type ErrorBody = Schemas["ErrorBody"];

export type Company = Schemas["CompanyOut"];
export type WatchedCompany = Schemas["WatchlistRow"];
export type Job = Schemas["JobOut"];
export type JobSource = Schemas["JobSource"];
export type AtsProvider = Schemas["AtsProvider"];
export type JobDetail = Schemas["JobDetail"];
export type DescriptionIn = Schemas["DescriptionIn"];
export type RateJob = Schemas["RateJob"];
export type NextToRate = Schemas["NextToRate"];
export type RatingIn = Schemas["RatingIn"];
export type RatingVerdict = Schemas["RatingVerdict"];
export type Application = Schemas["ApplicationOut"];
export type ApplicationExists = Schemas["ApplicationExists"];
export type ApplicationCreate = Schemas["ApplicationCreate"];
export type ApplicationStatus = Schemas["ApplicationStatus"];
export type ApplicationOutcome = Schemas["ApplicationOutcome"];
export type ApplicationChannel = Schemas["ApplicationChannel"];
export type RoleApplication = Schemas["RoleApplication"];
export type PreparedForm = Schemas["PreparedFormOut"];
export type FormField = Schemas["PreparedField"];
export type FormAnswer = Schemas["Answer"];
export type AnswerSource = Schemas["Answer"]["source"];
export type AnswerEdit = Schemas["AnswerEdit"];
export type Blocker = Schemas["Blocker"];
export type FieldFill = Schemas["FieldFill"];
export type ReviewItem = Schemas["ReviewItemOut"];
export type ReviewKind = Schemas["ReviewKind"];
export type ReviewStatus = Schemas["ReviewStatus"];
export type ReviewDecision = Schemas["ReviewDecision"];
export type ApplicationSubject = Schemas["ApplicationSubject"];
export type OutreachSubject = Schemas["OutreachSubject"];
export type OutreachDraft = Schemas["OutreachDraftOut"];
export type OutreachStatus = Schemas["OutreachStatus"];
export type Recipient = Schemas["RecipientOut"];
export type OutreachKind = Schemas["OutreachKind"];
export type ThreadStatus = Schemas["ThreadStatusOut"];
export type Contact = Schemas["ContactOut"];
export type RankedContact = Schemas["RankedContact"];
export type ContactKind = Schemas["ContactKind"];
export type EmailStatus = Schemas["EmailStatus"];
export type Event = Schemas["EventOut"];
export type ResumeVersion = Schemas["ResumeVersionOut"];
export type ResumeMode = Schemas["ResumeMode"];
export type TailoredSnapshot = Schemas["TailoredSnapshot"];
export type MasterResume = Schemas["MasterResume"];
export type Fact = Schemas["Fact"];
export type RoleAnswer = Schemas["RoleAnswer"];
export type DroppedBullet = Schemas["DroppedBullet"];
export type RoleQuestionsOut = Schemas["RoleQuestionsOut"];
export type RoleBulletsOut = Schemas["RoleBulletsOut"];
export type Preferences = Schemas["Preferences"];
export type Profile = Schemas["Profile-Output"];
export type ProfileInput = Schemas["Profile-Input"];
export type SchoolNames = Schemas["SchoolNamesIn"];
export type ProfileDraft = Schemas["ProfileDraft"];
export type BankAnswer = Schemas["BankAnswer-Input"];
export type SavedQuestion = Schemas["QuestionOut"];
export type SavedQuestions = Schemas["QuestionsOut"];
export type SavedAnswerIn = Schemas["AnswerIn"];
export type OpenQuestions = Schemas["OpenQuestions"];
export type OpenGroup = Schemas["OpenGroup"];
export type OpenField = Schemas["OpenField"];
export type BarredField = Schemas["BarredField"];
export type Propagated = Schemas["Propagated"];
export type ResumeImport = Schemas["ResumeImportOut"];
export type Onboarding = Schemas["OnboardingOut"];
export type AppSettings = Schemas["SettingsOut"];
export type GmailStatus = Schemas["GmailStatusOut"];
export type AtsAccount = Schemas["AtsAccountOut"];
export type CopilotPairing = Schemas["PairingOut"];
export type CopilotExtension = Schemas["CopilotExtension"];
export type CopilotPairingCreated = Schemas["PairingCreated"];
export type CopilotQueued = Schemas["QueuedApplication"];

export type Analytics = Schemas["Analytics"];
export type RateRow = Schemas["RateRow"];
export type WeekActivity = Schemas["WeekActivity"];
export type ApplicationDetail = Schemas["ApplicationDetail"];
export type InterviewStage = Schemas["InterviewStage"];
export type InterviewKind = Schemas["InterviewKind"];
export type InterviewIn = Schemas["InterviewIn"];

export type Page<T> = { items: T[]; total: number; limit: number; offset: number };

/** Query params accepted by a GET route, e.g. QueryOf<"/api/jobs">. */
export type QueryOf<P extends keyof paths> = paths[P] extends {
  get: { parameters: { query?: infer Q } };
}
  ? NonNullable<Q>
  : never;
