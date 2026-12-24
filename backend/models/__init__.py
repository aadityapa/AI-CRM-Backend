"""Karnex CRM ORM models (SQLAlchemy 2.0, PostgreSQL-only).

Importing this package registers every CRM table on Base.metadata —
Alembic's env.py relies on that for migrations.
"""
from models.base import Base, USERS_TABLE, USERS_FK, WorkMode  # noqa: F401
from models.masters import (  # noqa: F401
    AppSetting, CalendarYear, ContactRole, Currency, Department, Designation, DocumentType,
    FinancialYear, LeavePolicyType, Location, Skill, TaxRate, UserTablePreference
)
from models.customers import (  # noqa: F401
    BranchHolidayYear, ContactPerson, Customer, CustomerActivityLog, CustomerBillingPolicy, CustomerBranch,
    CustomerDocument, CustomerRateCard, CustomerStatus,
)
from models.opportunities import (  # noqa: F401
    Opportunity, OpportunityActivityLog, OpportunityApprovalStatus, OpportunityAttachment,
    OpportunityCtcSlab, OpportunitySkill, OppType, PipelineStage,
)
from models.requirements import (  # noqa: F401
    JobPostingStatus, Priority, Requirement, RequirementActivityLog, RequirementAttachment,
    RequirementJobPosting, RequirementPositionRequest, RequirementSkill, RequirementStatus,
    RequirementHiringManager, RequirementTaAssignment,
)
from models.candidates import (  # noqa: F401
    Candidate, CandidateEducation, CandidateExperience, CandidateSkill,
)
from models.resumes import AiInterviewStatus, AtsStatus, Resume, ResumeParseCache  # noqa: F401
from models.profiles import (  # noqa: F401
    CandidateProfile, CandidateProfileActivityLog, OfferHistory, OfferStatus, PipelineStatus,
    SkillEvaluation,
)
from models.projects import (  # noqa: F401
    BillingFrequency, BillingUnit, CommEntryType, Project, ProjectCommunicationMatrix,
    ProjectEmployee, ProjectEmployeeLeaveDetail, ProjectEmployeeRate, ProjectEmployeeReleaseEvent,
    ProjectLeavePolicy,
    ProjectStatus,
)
from models.timesheets import (  # noqa: F401
    AttendanceStatus, DayType, EntryLocation, LeavePeriod, Timesheet, TimesheetActivityLog,
    TimesheetAttachment, TimesheetEntry, TimesheetStatus,
)
from models.finance import (  # noqa: F401
    CompanyBankAccount, CreditNote, CreditNoteLine, CustomerReceipt, Expense, Invoice, InvoiceLine, InvoicePayment, InvoiceRevision,
    InvoiceRevisionStatus, PaymentStatus, POActivityLog,
    POEmployeeShare, POProjectAllocation, POStatus, POType, PurchaseOrder, TdsPayment, TdsReceipt, TdsRecord, TdsStatus,
)
from models.hr import (  # noqa: F401
    Employee, EmployeeEducation, EmployeeExperienceDetail, EmployeeLeaveBalance,
    EmployeeProjectHistory, ProfileType,
)
from models.leave import (  # noqa: F401
    CustomerLeavePolicy, Holiday, HolidayName, LeaveAccrualEvent, LeaveApplication, LeaveCreditConcept,
)
from models.rbac import Notification, Role, RoleName, UserRole  # noqa: F401
from models.email_outbox import EmailOutbox, EmailStatus  # noqa: F401
from models.notify_routes import ActionPermission, NotificationRoute, UserNotifyPref  # noqa: F401
from models.ai_links import AiInterviewLink  # noqa: F401
from models.scheduling import CandidateOutreach, InterviewEvent, InterviewSlot, SlotBooking  # noqa: F401
from models.support import SupportTicket, SupportTicketMessage, TicketPriority, TicketStatus, TICKET_CATEGORIES  # noqa: F401
from models.template_requests import TemplateRequest, TemplateRequestStatus  # noqa: F401
from models.access_templates import AccessTemplate  # noqa: F401
from models.user_profiles import UserProfile  # noqa: F401
from models.custom_roles import CustomRole, UserCustomRole  # noqa: F401
from models.user_access_log import UserAccessLog  # noqa: F401
from models.work_desk_marks import WorkDeskMark  # noqa: F401
from models.candidate_resumes import CandidateResume  # noqa: F401
from models.talent_pool import SkillSynonym, TalentSavedSearch, TalentSkillIndex  # noqa: F401
from models.bench import (  # noqa: F401
    BenchGroup, BenchGroupMember, EmployeeDailyActivity, EmployeeResume, EmployeeResumeVersion, EmployeeTask,
    TalentGroup, TalentGroupMember,
)
from models.training import CandidateMerge, TrainingInterview, TrainingPlan  # noqa: F401
from models.joining_documents import EmployeeJoiningDocument, JoiningDocumentType  # noqa: F401
from models.employee_portal import EmployeeCareerEntry, EmployeeReferral  # noqa: F401
from models.po_billing import POBillingPlanItem  # noqa: F401
from models.training_library import (  # noqa: F401
    TrainingAssessment, TrainingAssignment, TrainingAttempt, TrainingCourse, TrainingFileProgress, TrainingModule,
    TrainingProgress,
)
from models.company_leave import (  # noqa: F401
    CompanyHoliday, CompanyLeavePolicy, CompanyLeaveRule, EmployeeMentor, MentorCheckin,
)
from models.task_groups import (  # noqa: F401
    TaskActivity, TaskComment, TaskGroup, TaskGroupMember, TaskItem, TaskTestCase, TaskTestRun, TaskTestSpec,
    TaskTestSpecFile,
)
