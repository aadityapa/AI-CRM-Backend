"""Admin email administration: routing flows, per-user pause, and invitations.

This is the Users-tab backend for "never edit code when people change":

* /api/email-flows          — which roles receive which application email.
* /api/users/{id}/email-pause — stop mailing a leaver without touching data.
* /api/users/invite         — add a person by email alone; they get an
  invitation mail with a set-password link and finish their own profile.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, any_crm_role, get_crm_db, role_required
from models import NotificationRoute, RoleName, UserNotifyPref
from schemas.common import envelope
from services import users_admin as users_svc
from services.custom_roles import all_role_names
from services.email_outbox import app_url, queue_email, render_html, render_text
from services.notify import paused_user_ids

router = APIRouter(prefix="/api", tags=["CRM: Email flows (Admin)"])

admin_only = role_required()

#: Every routable event, with the DEFAULT the code falls back to when the
#: admin has not saved a row. Adding a new notify_roles(..., event=...) call
#: site only needs a line here to become admin-editable.
EVENTS: list[dict] = [
    {"event": "timesheet.submitted",
     "label": "Timesheet submitted for approval",
     "description": "Sent when Sales / an employee submits a monthly timesheet — the GM verifies it. "
                    "Everyone allowed to approve timesheets (by role, template or custom role) always "
                    "receives it too; the roles here add more people.",
     "default_roles": ["GM", "CEO"]},
    {"event": "leave.submitted",
     "label": "Leave application submitted",
     "description": "Sent when an employee applies for leave.",
     "default_roles": ["HR"]},
    {"event": "leave.rm_review",
     "label": "Leave request — the reporting manager decides",
     "description": "Sent to the applicant's reporting manager the moment they apply, so they can "
                    "approve or reject it from My leave ▸ Team requests. Only that manager receives it.",
     "default_roles": []},
    {"event": "leave.rm_approved",
     "label": "Leave approved by the manager — now with HR",
     "description": "When a policy asks for the manager AND HR: the manager approved, HR decides next. "
                    "Sent to the applicant and HR.",
     "default_roles": ["HR"]},
    {"event": "leave.decision",
     "label": "Leave approved / rejected — the employee is told",
     "description": "Sent to the employee when their leave is approved or rejected.",
     "default_roles": []},
    {"event": "leave.team_update",
     "label": "Leave decided — the other approver is told",
     "description": "When HR decides, the reporting manager is told (and HR when the manager decides).",
     "default_roles": ["HR"]},
    {"event": "leave.cancelled",
     "label": "Leave withdrawn / cancelled",
     "description": "Sent to the reporting manager and HR when an employee withdraws a request or "
                    "cancels an approved leave that has not started.",
     "default_roles": ["HR"]},
    {"event": "mentor.assigned",
     "label": "Mentor assigned",
     "description": "Sent to the new mentor and to the person they will guide.",
     "default_roles": []},
    {"event": "mentor.checkin",
     "label": "Weekly check-in written",
     "description": "Sent to the trainee when their mentor writes this week's check-in.",
     "default_roles": []},
    {"event": "mentor.checkin_due",
     "label": "Weekly check-in due (Friday)",
     "description": "Friday reminder to a mentor who has not written this week's check-in.",
     "default_roles": []},
    {"event": "leave.credit_repaired",
     "label": "Leave accrual repaired a missed month",
     "description": "Sent when the monthly leave-credit job finds a month that never ran and "
                    "credits it late. Balances are corrected automatically; this tells you which "
                    "months were affected, because anything already settled from them was wrong.",
     "default_roles": ["HR", "CEO"]},
    {"event": "interview.integrity_alert",
     "label": "AI interview terminated / integrity alert",
     "description": "Sent to the TA who scheduled an AI interview when the server terminates it for "
                    "repeated policy violations (tab switches, extra faces, dev tools…) — with the "
                    "strike count and a link to the candidate's AI Interview tab.",
     "default_roles": ["TA"]},
    {"event": "interview.candidate_in_lobby",
     "label": "Candidate opened the AI interview link",
     "description": "Sent to the TA who scheduled an AI interview the first time the candidate opens "
                    "the link — so they can Join from Interview Integrity, guide the candidate on the "
                    "device check (how to sit, the light, headphones) and watch the interview live.",
     "default_roles": ["TA"]},
    {"event": "project.close_scheduled",
     "label": "Project close scheduled",
     "description": "Sent when someone sets a project's last working day: who rolls off, on which "
                    "day, and the reason — so RMG can line up the next assignment before the bench.",
     "default_roles": ["RMG", "HR", "Sales_Head", "Admin"]},
    {"event": "project_employee.release_reminder",
     "label": "Planned release coming up",
     "description": "Sent 30, 15, 5, 2 and 1 days before the release date the customer gave for an "
                    "employee on a project — time to get an extension, a new project, or plan the exit.",
     "default_roles": ["Sales_Head", "Sales Manager", "RMG"]},
    {"event": "project_employee.release_changed",
     "label": "Release / extension recorded",
     "description": "Sent when someone records, extends or withdraws an employee's planned release "
                    "date on a project.",
     "default_roles": ["Sales_Head", "Sales Manager", "RMG"]},
    {"event": "project.closed",
     "label": "Project closed — team on the bench",
     "description": "Sent the day a project's team is moved to the bench (after its last working "
                    "day, or at once for a back-dated close), listing everyone who needs redeploying.",
     "default_roles": ["RMG", "HR", "Sales_Head", "Admin"]},
    {"event": "reports.revenue_month_close",
     "label": "Monthly revenue close (CEO)",
     "description": "Sent on the 1st of each month to Admin/CEO: last month's billing, collections, "
                    "margin, target attainment and the alert list, with a link to Reports ▸ Revenue.",
     "default_roles": ["Admin", "CEO"]},
    {"event": "ta.targets_set",
     "label": "Targets set for a TA",
     "description": "Sent to a TA when RMG (or Admin / CEO) sets, changes or removes their targets. "
                    "Only the TA named receives it.",
     "default_roles": ["TA"]},
    {"event": "requirement.ta_assigned",
     "label": "Position assigned to a TA",
     "description": "Sent to a TA when RMG / GM (or the Sales Head) assigns them to source a position — "
                    "the opportunity, how many positions, the priority and any note. Only the TAs "
                    "named on the assignment receive it.",
     "default_roles": ["TA"]},
    # The Hiring Manager (22 Oct 2026, services/hiring_managers.py).
    {"event": "requirement.hm_assigned",
     "label": "Hiring Manager assigned to a position",
     "description": "Sent to a Hiring Manager when RMG / GM puts them on a position — they will "
                    "confirm the JD & skills, review candidates and sign off the selection.",
     "default_roles": ["Hiring Manager"]},
    {"event": "requirement.hm_jd_review",
     "label": "JD & skills waiting for the Hiring Manager",
     "description": "Sent to the position's Hiring Managers when RMG approves it — the position opens "
                    "for sourcing once one of them confirms the JD & skills.",
     "default_roles": ["Hiring Manager"]},
    {"event": "requirement.hm_jd_decided",
     "label": "Hiring Manager decided on the JD",
     "description": "Tells RMG (the reviewer first) that the Hiring Manager confirmed the JD & skills, "
                    "or sent them back with what to change.",
     "default_roles": ["RMG"]},
    {"event": "profile.hm_review_requested",
     "label": "Candidate waiting for the Hiring Manager's review",
     "description": "Sent to the position's Hiring Managers when RMG hands a candidate to Sales — the "
                    "profile goes to the customer once they approve it.",
     "default_roles": ["Hiring Manager"]},
    {"event": "profile.hm_review_decided",
     "label": "Hiring Manager reviewed a candidate",
     "description": "Tells Sales (and the candidate's TAs) that the Hiring Manager approved the "
                    "candidate for the customer, or rejected them (RMG is told of a rejection too).",
     "default_roles": ["Sales"]},
    {"event": "profile.hm_signoff_requested",
     "label": "Selection waiting for the Hiring Manager's sign-off",
     "description": "Sent to the position's Hiring Managers when Sales submits the terms for a "
                    "selected candidate — the Sales Head approves after their sign-off.",
     "default_roles": ["Hiring Manager"]},
    {"event": "profile.hm_signoff_decided",
     "label": "Hiring Manager signed off a selection",
     "description": "Tells the Sales Head and Sales that the Hiring Manager signed off (or rejected) "
                    "the selection.",
     "default_roles": ["Sales_Head", "Sales"]},
    {"event": "requirement.positions_requested",
     "label": "Position change requested",
     "description": "Sent to RMG (and Sales Head) when Sales asks to increase or reduce the number of "
                    "positions on a requirement — with the old and new count, the reason and how many "
                    "candidates have already joined.",
     "default_roles": ["RMG", "Sales_Head"]},
    {"event": "requirement.positions_approved",
     "label": "Position change approved",
     "description": "Sent to TA and Sales Head (and the requester) when a headcount change is approved — "
                    "TA sources against the new target, so they are told the moment it moves.",
     "default_roles": ["TA", "Sales_Head"]},
    {"event": "requirement.positions_rejected",
     "label": "Position change rejected",
     "description": "Sent to the requester (and Sales Head) when RMG rejects a headcount change, with the note.",
     "default_roles": ["Sales_Head"]},
    {"event": "support.ticket_raised",
     "label": "Support ticket raised",
     "description": "Sent when someone raises a ticket from the Help & Support bot (bottom-right) — "
                    "who, what page, category, priority and their description.",
     "default_roles": ["Admin", "CEO"]},
    {"event": "support.ticket_replied",
     "label": "Support ticket reply",
     "description": "Sent to the other side of a ticket conversation: the user when Admin replies, "
                    "Admin/CEO (or the assignee) when the user replies.",
     "default_roles": []},
    {"event": "support.ticket_status",
     "label": "Support ticket status changed",
     "description": "Sent to the person who raised the ticket when Admin marks it In progress / Resolved / Closed.",
     "default_roles": []},
    {"event": "support.ticket_assigned",
     "label": "Support ticket assigned",
     "description": "Sent to the Admin/CEO a ticket is assigned to.",
     "default_roles": []},
    {"event": "invoice.revision_requested",
     "label": "Invoice change requested",
     "description": "Sent when Sales/Finance ask to change a generated invoice (with their reason) — "
                    "to the approvers (Sales / Sales Head) and to Admin, CEO and Sales Head for tracking.",
     "default_roles": ["Sales", "Sales_Head", "Admin", "CEO"]},
    {"event": "invoice.revision_approved",
     "label": "Invoice change approved / applied",
     "description": "Sent when an invoice change request is approved and applied (or applied directly by "
                    "Admin/CEO) — includes the before → after of every field.",
     "default_roles": ["Admin", "CEO", "Sales_Head", "Finance"]},
    {"event": "invoice.revision_rejected",
     "label": "Invoice change rejected",
     "description": "Sent to the requester, Admin, CEO and Sales Head when a change request is rejected.",
     "default_roles": ["Admin", "CEO", "Sales_Head"]},
    {"event": "invoice.proforma_ready",
     "label": "Proforma invoice ready for Finance review",
     "description": "Sent when the GM raises a Proforma invoice from an approved timesheet.",
     "default_roles": ["Finance"]},
    {"event": "invoice.proforma_returned",
     "label": "Proforma invoice returned to the GM",
     "description": "Sent when Finance sends a Proforma back with a reason — the GM, the Sales Manager / "
                    "Sales Head and RMG (and whoever filled the timesheet) check the timesheet, correct it "
                    "and resubmit, or the GM reissues it.",
     "default_roles": ["GM", "Sales Manager", "Sales_Head", "RMG"]},
    {"event": "timesheet.reopened",
     "label": "Timesheet reopened for correction",
     "description": "Sent to whoever filled the timesheet when it is reopened after Finance returned its "
                    "Proforma — correct it and submit again.",
     "default_roles": []},
    {"event": "invoice.generated",
     "label": "Original invoice generated",
     "description": "Sent when Finance generates the original (tax) invoice from a Proforma — "
                    "the Sales Manager / Sales Head sends it to the customer.",
     "default_roles": ["Sales Manager", "Sales_Head"]},
    {"event": "invoice.customer_approved",
     "label": "Customer approved an invoice — add the IRN",
     "description": "Sent when the Sales Manager / Sales Head confirms the customer accepted the original "
                    "invoice unchanged — Finance records the e-invoice IRN and Acknowledgement No.",
     "default_roles": ["Finance"]},
    {"event": "invoice.closure_approved",
     "label": "Admin / CEO approved a collected invoice",
     "description": "Sent when Admin / CEO sign off an invoice that is collected in full and whose TDS "
                    "is received — the invoice is closed.",
     "default_roles": ["Finance"]},
    {"event": "opportunity.submitted",
     "label": "Opportunity awaiting approval",
     "description": "Sent when an opportunity is created or resubmitted for Sales Head approval.",
     "default_roles": ["Sales_Head"]},
    {"event": "opportunity.approved",
     "label": "Opportunity approved — RMG review",
     "description": "Sent when an approved opportunity auto-creates a requirement that needs RMG review.",
     "default_roles": ["RMG"]},
    {"event": "opportunity.stage_closed",
     "label": "Opportunity closed (Won / Lost / Partial / Rejected)",
     "description": "Sent when Sales closes a deal. Its requirement stops sourcing, so TA and RMG "
                    "must know or they keep working it.",
     "default_roles": ["TA", "RMG", "Sales_Head", "Admin", "CEO"]},
    {"event": "opportunity.stage_held",
     "label": "Opportunity put on hold (Customer Hold / Sales Hold)",
     "description": "Sent when a deal is parked. Sourcing pauses and resumes to the same status.",
     "default_roles": ["TA", "RMG", "Sales_Head", "Admin", "CEO"]},
    {"event": "opportunity.stage_reactivated",
     "label": "Opportunity reactivated",
     "description": "Sent when a closed or held deal goes back to Active and sourcing resumes.",
     "default_roles": ["TA", "RMG", "Sales_Head", "Admin", "CEO"]},
    {"event": "requirement.submitted",
     "label": "Requirement submitted for approval",
     "description": "Sent when a requirement is submitted for Sales Head approval.",
     "default_roles": ["Sales_Head"]},
    {"event": "requirement.sales_approved",
     "label": "Requirement approved by Sales Head",
     "description": "Sent when Sales Head approves a requirement and it needs RMG review.",
     "default_roles": ["RMG"]},
    {"event": "requirement.engineering_approved",
     "label": "Requirement open for sourcing",
     "description": "Sent when engineering approves a requirement and sourcing can start.",
     "default_roles": ["TA"]},
    # Screening (26 Sep 2026): these two used to fire outside this list, so
    # nobody could see or re-route them. Whatever the route says, everyone who
    # may Shortlist (RMG role · GM custom role · a template's Approvals) is
    # ALWAYS added — `candidate_profiles.screening_notify_user_ids`.
    # Public application link (19 Oct 2026): a candidate applied via the link
    # a TA posted on Naukri / LinkedIn — the position's assigned TAs hear first.
    {"event": "apply_link.application",
     "label": "Candidate applied via the public application link",
     "description": "Sent to the TAs assigned to the position (every TA when none is assigned) when a "
                    "candidate applies through the application link. The candidate waits at Sourcing.",
     "default_roles": ["TA"]},
    # Karnex Careers (3 Nov 2026): one public page for every open position.
    {"event": "careers.application",
     "label": "Candidate applied on the careers page",
     "description": "Sent to the TAs assigned to the position (every TA when none is assigned) when a "
                    "candidate applies on the public careers page. They are already interested and wait at "
                    "Sourcing for Technical Screening.",
     "default_roles": ["TA"]},
    # My Workspace (25 Nov 2026): an employee applies to an open position from their own login.
    {"event": "employee.internal_application",
     "label": "Employee applied to an open position (My Workspace)",
     "description": "Sent to the TAs assigned to the position (every TA when none is assigned) when a "
                    "Karnex employee applies from My Workspace with their Karnex resume. They wait at "
                    "Sourcing, already interested, marked Internal.",
     "default_roles": ["TA"]},
    # Status → login (30 Dec 2026, services/employee_login.py).
    {"event": "employee.admin_login_left_on",
     "label": "Inactive employee still has an Admin / CEO login",
     "description": "Sent when a person is made Inactive on Employees but their login holds Admin / CEO, so it "
                    "was not switched off by itself: an Admin decides.",
     "default_roles": ["Admin", "CEO"]},
    # My Workspace (27 Nov 2026): an employee refers a friend.
    {"event": "employee.referral",
     "label": "Employee referred a friend (My Workspace)",
     "description": "Sent to the position's TAs (every TA when none is assigned, or when no position was "
                    "picked) when a Karnex employee refers someone from My Workspace. With a position the "
                    "friend waits at Sourcing, already interested; without one they are in Candidates / the "
                    "Talent Pool.",
     "default_roles": ["TA"]},
    {"event": "careers.general_application",
     "label": "Résumé sent from the careers page (no position)",
     "description": "Sent to TA when someone sends a résumé from the careers page without picking a "
                    "position. They join Candidates and the Talent Pool.",
     "default_roles": ["TA"]},
    {"event": "profile.candidate_held",
     "label": "Candidate put on hold / released",
     "description": "Sent to the TAs who work the candidate when anyone (TA, RMG, Sales, HR) puts the "
                    "candidate on hold with a reason, or releases the hold.",
     "default_roles": ["TA"]},
    {"event": "profile.ta_closed",
     "label": "TA rejected / recorded a withdrawal",
     "description": "Sent when a TA rejects a candidate at Sourcing or records that the candidate withdrew. "
                    "Everyone who may screen — RMG and GM — is always included.",
     "default_roles": ["RMG", "GM"]},
    {"event": "profile.rmg_screening_requested",
     "label": "New applicant awaiting RMG screening",
     "description": "Sent when a TA applies a candidate to an opportunity (one per candidate; one "
                    "summary per bulk upload). Everyone who may screen — RMG and GM — is always "
                    "included; add roles here to copy others.",
     "default_roles": ["RMG", "GM"]},
    {"event": "profile.rmg_screening_sla",
     "label": "Applicants waiting on RMG screening too long",
     "description": "Daily reminder listing applicants past the screening SLA "
                    "(Settings ▸ scheduler.rmg_screening_sla_hours). Everyone who may screen is always "
                    "included.",
     "default_roles": ["RMG", "GM"]},
    # Candidate stage arrivals — ONE ROW PER STAGE (2 Sep 2026). A single
    # "candidate.stage_arrival" row used to cover every stage, so customising
    # it for one team redirected every other team's hand-off too: HR stopped
    # hearing about Pre Onboarding the day someone saved a route for Sales.
    # Generated from the pipeline's own owner map, so the list here can never
    # drift from the roles the code actually notifies — appended below.
    {"event": "candidate.joined",
     "label": "Candidate joined",
     "description": "Sent when HR marks a candidate Joined — to every team that carried them "
                    "through the pipeline, and to leadership.",
     "default_roles": ["TA", "RMG", "Sales", "Sales_Head", "Admin", "CEO"]},
    # TA's side of the screening flow (28 Sep 2026): these fired outside the
    # list, so nobody could see or re-word them.
    {"event": "profile.rmg_screening_decided",
     "label": "Technical Screening decided",
     "description": "Sent to the TA who applied a candidate when RMG / GM shortlist or reject them at "
                    "Technical Screening.",
     "default_roles": ["TA"]},
    {"event": "profile.location_missing",
     "label": "Candidate location missing",
     "description": "Sent to the TA who added a profile when the candidate's Location or Preferred "
                    "Location is blank — Sales and HR need both.",
     "default_roles": ["TA"]},
    {"event": "profile.ai_l1_requested",
     "label": "Schedule the AI L1",
     "description": "Sent to the TA owner when RMG / GM choose the AI L1 route after a shortlist — TA "
                    "then gets the Schedule AI L1 button.",
     "default_roles": ["TA"]},
    {"event": "candidate.l1_requested",
     "label": "Schedule the manual L1",
     "description": "Sent to the TA owner when RMG / GM choose a manual L1 instead of the AI interview.",
     "default_roles": ["TA"]},
    {"event": "candidate.l2_requested",
     "label": "Schedule the L2",
     "description": "Sent to the TA owner when RMG / GM ask for an L2 after recording the L1 verdict.",
     "default_roles": ["TA"]},
    {"event": "profile.ai_l1_skipped",
     "label": "AI L1 skipped",
     "description": "Sent to the TA owner when RMG / GM skip the AI interview and review the CV alone.",
     "default_roles": ["TA"]},
    {"event": "profile.fast_tracked",
     "label": "Internal candidate sent straight to Sales",
     "description": "Sent to the TA who applied a candidate when RMG / GM fast-track them to Sales "
                    "for customer screening from the RMG Desk (an existing Karnex employee — "
                    "L1 and L2 skipped), so no interview gets booked. Sales hears through the "
                    "Sales Screening hand-off.",
     "default_roles": ["TA"]},
    {"event": "candidate.notice_period_requested",
     "label": "Collect the candidate's notice period",
     "description": "Sent to the TA owner when RMG submits a candidate to Sales and ticks "
                    "'ask TA to collect the notice period'.",
     "default_roles": ["TA"]},
    {"event": "candidate.offer_submitted",
     "label": "Terms submitted for Sales Head approval",
     "description": "Sent to TA, RMG and HR when Sales submits a candidate's rate and onboarding "
                    "date for Sales Head approval (Sales Head is told by the stage-arrival flow).",
     "default_roles": ["TA", "RMG", "HR"]},
    {"event": "candidate.hr_screening",
     "label": "Approved — HR round next",
     "description": "Sent to TA, RMG and HR when Sales Head approves the terms: the candidate is in "
                    "HR Discussion and TA schedules the HR round.",
     "default_roles": ["TA", "RMG", "HR"]},
    {"event": "candidate.round_scheduled",
     "label": "Interview round scheduled — panel notified",
     "description": "Sent to the team whose round it is (RMG for L1–L4, HR for the HR round, Sales for "
                    "the customer's) when TA books a round from the Applied Candidates tab or the "
                    "Interviews tab. Roles here are the DEFAULT; the round decides the recipient.",
     "default_roles": []},
    {"event": "interview.no_show",
     "label": "Candidate did not join — panel reported a no-show",
     "description": "Sent when the interviewer of a Technical L1–L4 round reports from My Interviews "
                    "that the candidate did not join: the reason and the panel's note go to the "
                    "candidate's TAs and the screeners (RMG / GM) so the round is booked again.",
     "default_roles": ["TA", "RMG", "GM"]},
    {"event": "talent_pool.saved_search_alert",
     "label": "Talent Pool — new matches for a saved search",
     "description": "Once a day, to the owner of a saved Talent Pool search with alerts on, when people "
                    "who did not match before now match (a new CV, a skill proven in an interview, someone "
                    "back in the pool). One bell + one email per search, listing the new names.",
     "default_roles": []},
    {"event": "talent_pool.retention_warning",
     "label": "Talent Pool — candidates about to leave the pool",
     "description": "Daily digest to the TA who added candidates whose retention period ends in 30 days "
                    "(no activity for a long time). Pressing Keep on the Talent Pool's Retention tab resets "
                    "a candidate's clock.",
     "default_roles": []},
    {"event": "talent_pool.candidate_opted_out",
     "label": "Talent Pool — a candidate asked to be removed",
     "description": "To the TA who added the candidate, when the candidate used the “Remove me from your "
                    "talent pool” link in one of our emails. They are no longer searched, suggested or sent "
                    "opening emails.",
     "default_roles": []},
    {"event": "training.result",
     "label": "Training re-interview result — the trainer is told",
     "description": "Sent to the plan's trainer when a training re-interview is scored: passed (ready to "
                    "place) or not yet (keep training), with a link to the plan.",
     "default_roles": []},
    {"event": "bench.escalation",
     "label": "Bench 30+ days — weekly digest to RMG / GM",
     "description": "Once a week: everyone on the bench for more than 30 days, with their skills — place "
                    "them, start a training plan or move them to a group.",
     "default_roles": ["RMG"]},
    {"event": "bench.resume_shared",
     "label": "Resume shared with Sales",
     "description": "RMG / GM sent a bench person's company-format resume to Sales: a Word and a PDF link "
                    "(valid 14 days, no login needed) to forward to the customer.",
     "default_roles": []},
    {"event": "talent_pool.freshness",
     "label": "Talent Pool — records that need a call (weekly)",
     "description": "Once a week to each TA: how many of their candidates have a CV older than 6 months or "
                    "notice / CTC not confirmed for 90 days.",
     "default_roles": []},
    {"event": "training.assigned",
     "label": "Training given — the employee is told",
     "description": "Sent to the employee when RMG / GM or their Report Manager gives them a course (or more "
                    "modules of one): the course, how many modules, the due date, and a link to My Workspace "
                    "▸ Training. Only that person receives it.",
     "default_roles": []},
    {"event": "training.module_done",
     "label": "Training test submitted — RMG / manager told",
     "description": "Sent to RMG and to the employee's Report Manager when the employee submits a test: the "
                    "file or module, the score and whether they passed. Admin / CEO are left out unless they are "
                    "that person's Report Manager. Switch it off here to stop it for everyone.",
     "default_roles": ["RMG"]},
    {"event": "training.reminder",
     "label": "Training reminder — the employee is nudged",
     "description": "Sent to the employee when RMG / GM or their Report Manager presses Remind on the training "
                    "overview: each course in progress, where they are and the due date, with an optional note.",
     "default_roles": []},
    # Task groups (21 Dec 2026) — each goes to the one person concerned.
    {"event": "task_group.member_added", "label": "Task group — you were added",
     "description": "Sent to a person when an Owner / Manager adds them to a task group.", "default_roles": []},
    {"event": "task_group.task_assigned", "label": "Task group — a task was given to you",
     "description": "Sent to the person a task is given to (on create or when it is reassigned).", "default_roles": []},
    {"event": "task_group.review_requested", "label": "Task group — your review is asked",
     "description": "Sent to the reviewer when a task moves to Code Review.", "default_roles": []},
    {"event": "task_group.review_decided", "label": "Task group — review approved / sent back",
     "description": "Sent to the task's owner when the reviewer completes it or sends it back.", "default_roles": []},
    {"event": "task_group.task_blocked", "label": "Task group — a task is blocked",
     "description": "Sent to the group's Owners / Managers (and the person on the task) with the reason.",
     "default_roles": []},
    {"event": "task_group.blocked_long", "label": "Task group — blocked for days",
     "description": "Daily: a task blocked for 2+ days → the group's Owners / Managers.", "default_roles": []},
    {"event": "task_group.mentioned", "label": "Task group — you were @mentioned",
     "description": "Sent to everyone @mentioned in a task comment.", "default_roles": []},
    {"event": "task_group.commented", "label": "Task group — new comment on your task",
     "description": "Sent to the task's assignee and reviewer when someone comments.", "default_roles": []},
    {"event": "task_group.test_failed", "label": "Task group — a test case failed",
     "description": "Sent to the person on the linked task when a test case is recorded as Fail.",
     "default_roles": []},
    {"event": "employee.task_assigned",
     "label": "Task from RMG — the employee is told",
     "description": "Sent to the employee (their own login) when RMG / GM assign them a task on "
                    "Bench & Deployed: the task, its priority and due date, and a link to My Workspace. "
                    "Only that person receives it.",
     "default_roles": []},
    {"event": "interview.panel_assigned",
     "label": "You are taking this interview — panel member notified",
     "description": "Sent to the employee named as the interviewer of a Technical L1–L4 round, when "
                    "their Employees record is linked to a login (by user link or official mailbox): "
                    "the candidate, the time, the meeting link, and where to record the feedback "
                    "(My Interviews). Only that person receives it.",
     "default_roles": []},
    {"event": "candidate.customer_slots_proposed",
     "label": "Customer slots offered — TA schedules",
     "description": "Sent to the candidate's TAs (who applied them and who sent them for screening) when "
                    "Sales moves a candidate to Customer Interviewing with the slots the customer "
                    "offered: TA confirms the candidate's availability and schedules the round.",
     "default_roles": ["TA"]},
    {"event": "candidate.hr_requested",
     "label": "HR round requested",
     "description": "Sent to the TA owner when HR (at HR Discussion) asks for the HR round to be booked.",
     "default_roles": ["TA"]},
    {"event": "candidate.round_rejected",
     "label": "Rejected at an interview round",
     "description": "Sent to the TA who sourced the candidate (and to Sales for customer rounds) when a "
                    "customer or RMG round is recorded as No Hire and the candidacy closes.",
     "default_roles": ["TA", "Sales"]},
    {"event": "candidate.out_of_budget",
     "label": "Out of budget — HR flag at Pre-Onboarding",
     "description": "Sent to Sales Head, the Sales Manager and the Sales person who submitted the terms "
                    "when HR finds the candidate's CTC / joining date does not fit at Pre-Onboarding.",
     "default_roles": ["Sales_Head", "Sales Manager", "Sales"]},
    {"event": "candidate.budget_resolved",
     "label": "Budget reply from Sales",
     "description": "Sent to HR when Sales / Sales Head reply to the out-of-budget flag after talking to "
                    "the customer (optionally with revised terms).",
     "default_roles": ["HR"]},
    {"event": "candidate.hr_scheduled",
     "label": "HR round scheduled",
     "description": "Sent to HR (or the TA owner, when HR scheduled it directly) once the HR round "
                    "is booked.",
     "default_roles": ["HR"]},
    {"event": "candidate.offer_approve",
     "label": "Offer approved by Sales Head",
     "description": "Sent to the Sales person who submitted the terms when Sales Head approves them "
                    "(the candidate moves to Pre Onboarding; HR is told by the stage-arrival flow).",
     "default_roles": ["Sales"]},
    {"event": "candidate.offer_send_back",
     "label": "Offer sent back to Sales",
     "description": "Sent to the submitting Sales person when Sales Head sends the rate / onboarding "
                    "date back to be redone.",
     "default_roles": ["Sales"]},
    {"event": "candidate.offer_reject",
     "label": "Candidate rejected at Sales Head approval",
     "description": "Sent to the submitting Sales person when Sales Head rejects the candidate.",
     "default_roles": ["Sales"]},
    {"event": "candidate.l2_scheduled",
     "label": "L2 face-to-face scheduled",
     "description": "Sent when an L2 face-to-face round is scheduled for a candidate.",
     "default_roles": ["TA"]},
    {"event": "ai_interview.completed",
     "label": "AI interview completed",
     "description": "Sent when a candidate finishes the AI interview, with the score.",
     "default_roles": ["TA"]},
    {"event": "ai_interview.passed_review",
     "label": "AI L1 passed — needs review",
     "description": "Sent when a candidate passes the AI L1 threshold and the report needs a decision.",
     "default_roles": ["RMG"]},
    {"event": "ai_interview.failed_review",
     "label": "AI L1 not cleared — needs a decision",
     "description": "Sent to everyone who screens (RMG · GM) when a candidate scores below the AI L1 "
                    "threshold: reject them, or take a manual L1 when the AI read looks wrong.",
     "default_roles": ["RMG", "GM"]},
    {"event": "ai_interview.rescheduled",
     "label": "AI L1 rescheduled — fresh link sent",
     "description": "Sent to everyone who screens (RMG · GM) when TA sends a candidate a new AI L1 "
                    "link after one that was not attempted or not cleared, with the reason — so "
                    "nobody acts on the old result meanwhile.",
     "default_roles": ["RMG", "GM"]},
    {"event": "interview.result_recorded",
     "label": "Interview done — result to review",
     "description": "Sent to everyone who screens (RMG · GM) when someone else records an interview "
                    "verdict (a customer round, a panel interviewer). It links to the RMG Desk's "
                    "\"Results to review\" list, where the result stays highlighted until marked reviewed.",
     "default_roles": ["RMG", "GM"]},
    {"event": "interview.feedback_due",
     "label": "Interview over — feedback due",
     "description": "Sent when an interview's time has passed and no verdict is recorded, to whoever "
                    "owns the round: RMG / GM for L1–L4, HR for the HR round, Sales · Sales Head · Sales "
                    "Manager and the candidate's TAs for the customer's rounds — then once a day until it "
                    "is recorded (Settings ▸ Operations). Roles here are the DEFAULT; the round decides "
                    "the recipient.",
     "default_roles": []},
    {"event": "slot.confirmed",
     "label": "Interview slot confirmed",
     "description": "Sent when a candidate confirms an interview slot and AI L1 is scheduled.",
     "default_roles": ["TA"]},
    {"event": "slot.manual_followup",
     "label": "Shortlisted — manual follow-up needed",
     "description": "Sent when a resume clears the auto-shortlist threshold but has no email/phone for the invite.",
     "default_roles": ["TA"]},
    {"event": "timesheet.invoice_undone",
     "label": "Invoice undone by Admin/CEO",
     "description": "Sent to Finance when Admin/CEO rejects an already-invoiced timesheet and the "
                    "invoice is deleted with it (payments reversed, PO balance restored).",
     "default_roles": ["Finance"]},
    {"event": "timesheet.due_reminder",
     "label": "Timesheet due — reminder to the employee",
     "description": "Sent by the daily scheduler to employees whose previous-month timesheet is not submitted.",
     "default_roles": []},
    {"event": "timesheet.due_digest",
     "label": "Timesheet due — digest to approvers",
     "description": "Daily scheduler digest listing everyone still due for the previous month.",
     "default_roles": ["HR", "RMG"]},
    {"event": "po.expiry_warning",
     "label": "Purchase order expiring / expired",
     "description": "Milestone notices before expiry (45/30/15/5/1 days), on the expiry day, and while overdue.",
     "default_roles": ["Finance", "Sales_Head"]},
    {"event": "invoice.auto_drafted",
     "label": "Invoice auto-generated (recurring billing)",
     "description": "Sent when the scheduler raises an invoice for a recurring-billing project, or when one needs manual attention.",
     "default_roles": ["Finance"]},
    {"event": "template_request.created",
     "label": "Interview template requested",
     "description": "Sent when TA raises a request for an interview template.",
     "default_roles": ["RMG"]},
    # ---- CANDIDATE-FACING DRAFTS (28 Aug 2026, user request) --------------
    # kind="candidate": the recipient is the candidate, not a role — editing
    # the draft here changes the wording with no code change. Tokens use
    # single braces {token}; unknown tokens pass through visibly.
    {"event": "candidate.slot_invite", "kind": "candidate",
     "label": "Candidate — pick your interview slot",
     "description": "Sent to the candidate with the public booking link after shortlisting.",
     "default_roles": [],
     "tokens": ["candidate", "role", "link", "company"]},
    {"event": "candidate.ai_invite", "kind": "candidate",
     "label": "Candidate — AI L1 interview invitation (link + access key)",
     "description": "Sent to the candidate when the AI L1 interview is scheduled — by a recruiter, or "
                    "automatically when the candidate confirms a slot.",
     "default_roles": [],
     "tokens": ["candidate", "role", "level", "when", "duration", "link", "access_key",
                "sender", "sender_designation", "sender_department", "sender_phone",
                "sender_email", "company", "company_name", "company_website"]},
    {"event": "candidate.l1_manual_invite", "kind": "candidate",
     "label": "Candidate — L1 interview invitation (manual route)",
     "description": "Sent to the candidate when TA schedules the human L1 round that replaces the AI "
                    "interview (calendar invite attached).",
     "default_roles": [],
     "tokens": ["candidate", "round", "team", "interviewer", "when", "link", "note", "company"]},
    {"event": "candidate.l2_invite", "kind": "candidate",
     "label": "Candidate — L2 interview invitation",
     "description": "Sent to the candidate when the L2 round is scheduled (calendar invite attached).",
     "default_roles": [],
     "tokens": ["candidate", "round", "team", "interviewer", "when", "link", "note", "company"]},
    {"event": "candidate.hr_invite", "kind": "candidate",
     "label": "Candidate — HR interview invitation",
     "description": "Sent to the candidate when the HR round is scheduled (calendar invite attached).",
     "default_roles": [],
     "tokens": ["candidate", "round", "team", "interviewer", "when", "link", "note", "company"]},
    {"event": "candidate.round_invite", "kind": "candidate",
     "label": "Candidate — customer interview invitation (Customer L1 / L2)",
     "description": "Sent to the candidate when a customer-side round is scheduled with a time and "
                    "meeting link (calendar invite attached).",
     "default_roles": [],
     "tokens": ["candidate", "round", "interviewer", "when", "link", "note", "company"]},
    {"event": "candidate.hiring_interest", "kind": "candidate",
     "label": "Candidate — we're hiring, interested?",
     "description": "The DEFAULT draft the 'Email selected' composer prefills on Suggested Candidates. "
                    "Keep the {{double-brace}} placeholders — they are filled per candidate at send time.",
     "default_roles": [],
     "tokens": ["{{first_name}}", "{{full_name}}", "{{role}}", "{{customer}}", "{{sender}}"]},
    {"event": "candidate.opening_interest", "kind": "candidate",
     "label": "Candidate — we have an opening, are you interested? (bulk upload)",
     "description": "Sent to every candidate a TA bulk-uploads onto an opportunity (when the upload's "
                    "\"Email each candidate\" box is ticked) and from the row's Opening email button. "
                    "The candidate replies to the TA; TA records Interested / Not interested on "
                    "Applied Candidates. The customer is never named.",
     "default_roles": [],
     "tokens": ["candidate", "first_name", "role", "experience", "location", "work_mode", "skills",
                "sender", "sender_designation", "sender_phone", "sender_email", "company",
                "company_name", "company_website"]},
    {"event": "candidate.ai_interview_reminder", "kind": "candidate",
     "label": "Candidate — AI interview reminder (1 day + 1 hour before)",
     "description": "Sent to the candidate one day before (when booked 12 h+ ahead) and one hour before "
                    "(when booked 90 min+ ahead) their AI interview, with the link and the device "
                    "checklist. Each goes once per slot; a rescheduled slot gets its own.",
     "default_roles": [],
     "tokens": []},
]


def _stage_arrival_events() -> list[dict]:
    """One routable event per pipeline stage that has an owner to notify.

    Built from `_ARRIVAL_NOTIFY_ROLE` — the map the transition code actually
    reads — so the Users tab always lists the stages that fire, with the role
    the code defaults to. A route saved for one stage touches that stage only.
    """
    from services.candidate_profiles import (
        _ARRIVAL_ACTION, _ARRIVAL_NOTIFY_ROLE, stage_arrival_event,
    )
    out = []
    for status, role in _ARRIVAL_NOTIFY_ROLE.items():
        pretty = status.replace("_", " ")
        out.append({
            "event": stage_arrival_event(status),
            "label": f"Candidate reaches {pretty}",
            "description": (f"Sent to {role.replace('_', ' ')} when a candidate profile arrives at "
                            f"{pretty}. {_ARRIVAL_ACTION.get(status, '')}").strip(),
            "default_roles": [role],
        })
    return out


EVENTS.extend(_stage_arrival_events())

#: Built-in roles only — kept for callers that need a static list. Pickers and
#: validation use `all_role_names(db)` so custom roles (GM, Sales Manager)
#: are routable too.
ALL_ROLES = [m.value for m in RoleName]


# Deliberately NOT pydantic's EmailStr: that type needs the optional
# email-validator package, and importing this module without it installed
# raises — which silently unregisters this whole router (the registry
# isolates failures) and turns every endpoint here into a 405 from the SPA
# catch-all. A plain regex has no such failure mode.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _clean_email(value: str) -> str:
    addr = (value or "").strip().lower()
    if not _EMAIL_RE.match(addr):
        raise ValueError(f"'{value}' is not a valid email address")
    return addr


class FlowIn(BaseModel):
    roles: list[str] = Field(default_factory=list)
    extra_emails: list[str] = Field(default_factory=list)
    enabled: bool = True
    #: Admin-authored wording (0071). None/empty = code-composed text.
    #: Placeholders: {subject} {body} {recipient} {company}.
    subject_template: str | None = Field(default=None, max_length=255)
    body_template: str | None = Field(default=None, max_length=8000)
    #: Custom drafts only (0093): rename / re-describe on save.
    label: str | None = Field(default=None, max_length=160)
    description: str | None = Field(default=None, max_length=500)

    @field_validator("extra_emails")
    @classmethod
    def _valid_extras(cls, v):
        return [_clean_email(e) for e in (v or [])]


class PauseIn(BaseModel):
    paused: bool


class InviteIn(BaseModel):
    email: str
    full_name: str = ""
    roles: list[str] = Field(default_factory=list)
    custom_roles: list[int] = Field(default_factory=list)   # GM, Sales Manager, …

    @field_validator("email")
    @classmethod
    def _valid_email(cls, v):
        return _clean_email(v)


#: Placeholders an admin-created draft may use. Filled by the composer that
#: offers the draft (it knows the candidate and the sender); anything else is
#: left literally for the writer to fill in.
CUSTOM_DRAFT_TOKENS = ["candidate", "first_name", "email", "role", "customer", "sender", "company"]

#: Placeholders every internal notification draft may use (see
#: email_outbox._apply_event_template).
INTERNAL_TOKENS = ["subject", "title", "message", "details", "action", "link",
                   "recipient", "company", "body"]


def _last_sent_examples(db: Session, events: list[str]) -> dict[str, dict]:
    """The most recent outbox row per event — the "format we actually sent",
    shown under each internal draft (3 Sep 2026, user request). One query."""
    from sqlalchemy import func as sa_func
    from models import EmailOutbox
    if not events:
        return {}
    try:
        latest = (
            select(EmailOutbox.event, sa_func.max(EmailOutbox.id).label("mid"))
            .where(EmailOutbox.event.in_(events))
            .group_by(EmailOutbox.event)
        ).subquery("l")
        rows = db.execute(
            select(EmailOutbox).join(latest, latest.c.mid == EmailOutbox.id)
        ).scalars().all()
        return {
            r.event: {
                "subject": r.subject,
                "body": r.body_text,
                "to": r.to_name or r.to_email,
                "sent_at": (r.sent_at or r.created_at).isoformat() if (r.sent_at or r.created_at) else None,
                "status": r.status.value if hasattr(r.status, "value") else str(r.status),
            }
            for r in rows
        }
    except Exception:  # pragma: no cover — examples are a nicety, never a blocker
        return {}


def _custom_flow(row: NotificationRoute) -> dict:
    return {
        "event": row.event,
        "label": row.label or row.event.split(".", 1)[-1].replace("-", " ").title(),
        "description": row.description or "Admin-created draft — offered in the email composer as “Use a draft”.",
        "kind": "custom",
        "tokens": list(CUSTOM_DRAFT_TOKENS),
        "roles": [], "extra_emails": [], "enabled": True, "default_roles": [],
        "subject_template": row.subject_template,
        "body_template": row.body_template,
        "default_subject": None, "default_body": None,
        "customized": True,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.get("/email-flows")
def list_email_flows(db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(admin_only)):
    from models.notify_routes import CUSTOM_DRAFT_PREFIX
    from services.candidate_comms import builtin_candidate_draft
    from services.email_outbox import INTERNAL_DEFAULT_BODY, INTERNAL_DEFAULT_SUBJECT
    all_rows = db.execute(select(NotificationRoute).order_by(NotificationRoute.id)).scalars().all()
    rows = {r.event: r for r in all_rows}
    internal_events = [s["event"] for s in EVENTS if s.get("kind", "internal") == "internal"]
    examples = _last_sent_examples(db, internal_events)
    flows = []
    for spec in EVENTS:
        row = rows.get(spec["event"])
        kind = spec.get("kind", "internal")
        # The CURRENT built-in wording (3 Sep 2026, user request): the editor
        # prefills with it so an admin sees what goes out today and changes
        # exactly that, instead of guessing from an empty box. Internal
        # notifications show the layout every one of them is composed with,
        # plus the last one actually sent as a worked example.
        if kind == "candidate":
            default = builtin_candidate_draft(spec["event"])
        else:
            default = {"subject": INTERNAL_DEFAULT_SUBJECT, "body": INTERNAL_DEFAULT_BODY}
        flows.append({
            **spec,
            "kind": kind,
            "tokens": spec.get("tokens", INTERNAL_TOKENS if kind == "internal" else ["company"]),
            "roles": [str(x) for x in (row.roles or [])] if row else list(spec["default_roles"]),
            "extra_emails": [str(x) for x in (row.extra_emails or [])] if row else [],
            "enabled": bool(row.enabled) if row else True,
            "subject_template": row.subject_template if row else None,
            "body_template": row.body_template if row else None,
            "default_subject": (default or {}).get("subject"),
            "default_body": (default or {}).get("body"),
            "last_sent": examples.get(spec["event"]),
            "customized": row is not None,
        })
    # Admin-created drafts (0093) come after the code-defined ones.
    for row in all_rows:
        if row.event.startswith(CUSTOM_DRAFT_PREFIX):
            flows.append(_custom_flow(row))
    return envelope(data={
        "flows": flows,
        "all_roles": all_role_names(db),
        "paused_user_ids": sorted(paused_user_ids(db)),
        "custom_tokens": list(CUSTOM_DRAFT_TOKENS),
    })


@router.get("/email-drafts/custom")
def list_custom_drafts(db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(any_crm_role)):
    """The admin-created drafts, for the composers' "Use a draft" picker —
    readable by anyone who can write an email, not only Admin."""
    from models.notify_routes import CUSTOM_DRAFT_PREFIX
    rows = db.execute(
        select(NotificationRoute)
        .where(NotificationRoute.event.like(f"{CUSTOM_DRAFT_PREFIX}%"))
        .order_by(NotificationRoute.label, NotificationRoute.id)
    ).scalars().all()
    return envelope(data=[{
        "key": r.event, "label": r.label or r.event,
        "description": r.description or "",
        "subject": r.subject_template or "", "body": r.body_template or "",
    } for r in rows], meta={"tokens": list(CUSTOM_DRAFT_TOKENS)})


class CustomDraftIn(BaseModel):
    label: str = Field(min_length=2, max_length=160)
    description: str | None = Field(default=None, max_length=500)
    subject: str = Field(min_length=1, max_length=255)
    body: str = Field(min_length=1, max_length=8000)


def _slug(label: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", label.strip().lower()).strip("-")
    return s[:40] or "draft"


@router.post("/email-flows/custom")
def create_custom_draft(body: CustomDraftIn, db: Session = Depends(get_crm_db),
                        user: CurrentUser = Depends(admin_only)):
    """A new admin-authored draft (3 Sep 2026, user request: "if I want any
    another email in Email Drafts I also do"). Keyed `custom.<slug>`; a
    duplicate label gets a numeric suffix rather than a 409 — two drafts can
    legitimately share a name across teams."""
    from models.notify_routes import CUSTOM_DRAFT_PREFIX
    base = f"{CUSTOM_DRAFT_PREFIX}{_slug(body.label)}"
    event, n = base, 2
    while db.execute(select(NotificationRoute.id).where(NotificationRoute.event == event)).first():
        event = f"{base}-{n}"[:64]
        n += 1
    row = NotificationRoute(
        event=event, roles=[], extra_emails=[], enabled=True,
        subject_template=body.subject.strip(), body_template=body.body.strip(),
        label=body.label.strip(), description=(body.description or "").strip() or None,
        updated_by=user.id,
    )
    db.add(row)
    db.commit()
    return envelope(data=_custom_flow(row), message=f"Draft '{row.label}' created")


@router.put("/email-flows/{event}")
def save_email_flow(event: str, body: FlowIn,
                    db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(admin_only)):
    from models.notify_routes import CUSTOM_DRAFT_PREFIX
    spec = next((s for s in EVENTS if s["event"] == event), None)
    is_custom = spec is None and event.startswith(CUSTOM_DRAFT_PREFIX)
    if spec is None and not is_custom:
        raise HTTPException(status_code=404, detail="Unknown email flow")
    bad = [r for r in body.roles if r not in all_role_names(db)]
    if bad:
        raise HTTPException(status_code=400, detail=f"Unknown role(s): {', '.join(bad)}")
    if (spec is not None and spec.get("kind", "internal") != "candidate"
            and body.enabled and not body.roles and not body.extra_emails):
        raise HTTPException(
            status_code=400,
            detail="An enabled flow needs at least one role or extra email — or disable it instead",
        )
    row = db.execute(
        select(NotificationRoute).where(NotificationRoute.event == event)
    ).scalars().first()
    if row is None:
        if is_custom:
            raise HTTPException(status_code=404, detail="Unknown draft")
        row = NotificationRoute(event=event)
        db.add(row)
    # Empty string = clear the template (back to code-composed text).
    new_subject = (body.subject_template or "").strip() or None
    new_body = (body.body_template or "").strip() or None
    if is_custom and (not new_subject or not new_body):
        raise HTTPException(status_code=400, detail="A custom draft needs both a subject and a body")
    row.roles = list(body.roles)
    row.extra_emails = [str(e) for e in body.extra_emails]
    row.enabled = body.enabled
    row.subject_template = new_subject
    row.body_template = new_body
    if is_custom:
        if body.label is not None and body.label.strip():
            row.label = body.label.strip()
        if body.description is not None:
            row.description = body.description.strip() or None
    row.updated_by = user.id
    db.commit()
    label = spec["label"] if spec else (row.label or event)
    return envelope(
        data={"event": event, "roles": row.roles, "extra_emails": row.extra_emails,
              "enabled": row.enabled, "subject_template": row.subject_template,
              "body_template": row.body_template, "label": row.label,
              "description": row.description},
        message=f"{'Draft' if is_custom else 'Email flow'} '{label}' saved",
    )


@router.delete("/email-flows/{event}")
def reset_email_flow(event: str, db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(admin_only)):
    """Back to the code default (removes the customization row) — or, for an
    admin-created draft, deletes it."""
    from models.notify_routes import CUSTOM_DRAFT_PREFIX
    row = db.execute(
        select(NotificationRoute).where(NotificationRoute.event == event)
    ).scalars().first()
    if row is not None:
        db.delete(row)
        db.commit()
    if event.startswith(CUSTOM_DRAFT_PREFIX):
        return envelope(data={"event": event}, message="Draft deleted")
    return envelope(data={"event": event}, message="Flow reset to default")


# ------------------------------------------------------------- email pause


@router.post("/users/{user_id}/email-pause")
def set_email_pause(user_id: int, body: PauseIn,
                    db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(admin_only)):
    """Pause / resume application email for one user (leavers, long absences,
    test accounts).

    Deliberately separate from deactivation: pausing keeps their login and
    history intact while making sure nothing is sent to their mailbox. Since
    14 Dec 2026 the stop is by ADDRESS too (services/email_block.py), so no
    mail at all reaches them — notifications, candidate mail, invites, resets.
    """
    _set_stopped(db, [user_id], body.paused, user)
    db.commit()
    return envelope(
        data={"user_id": user_id, "email_paused": body.paused},
        message="Emails stopped for this login" if body.paused else "Emails turned back on for this login",
    )


def _set_stopped(db: Session, user_ids: list[int], paused: bool, actor) -> list[int]:
    """Flip the flag for each id; audit only real changes. Returns the changed ids."""
    from services import access_audit
    from services.email_block import invalidate
    changed: list[int] = []
    for uid in dict.fromkeys(int(i) for i in user_ids):
        pref = db.get(UserNotifyPref, uid)
        if pref is None:
            pref = UserNotifyPref(user_id=uid, email_paused=False)
            db.add(pref)
        if bool(pref.email_paused) == paused:
            continue
        pref.email_paused = paused
        pref.updated_by = getattr(actor, "id", None)
        changed.append(uid)
        access_audit.record(db, actor=actor, target_user_id=uid,
                            action="user.email_stopped" if paused else "user.email_resumed",
                            summary="All emails to this login stopped" if paused
                            else "Emails to this login turned back on", commit=False)
    db.flush()
    invalidate()
    return changed


class EmailStopIn(BaseModel):
    user_ids: list[int] = Field(min_length=1, max_length=500)
    paused: bool


@router.get("/email-stops")
def list_email_stops(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(admin_only)):
    """14 Dec 2026 — every login with whether its email is stopped, for the
    "Stop emails" dialog (Access Control ▸ Users). Test-looking logins flagged."""
    import sqlalchemy as sa
    from services.email_block import looks_like_test
    paused = paused_user_ids(db)
    rows = db.execute(sa.text(
        "SELECT id, full_name, email, username, COALESCE(is_active, TRUE) FROM registration_data ORDER BY id"
    )).all()
    out = [{"id": r[0], "name": (r[1] or r[3] or f"User #{r[0]}"), "email": r[2] or "", "username": r[3] or "",
            "active": bool(r[4]), "stopped": r[0] in paused,
            "looks_test": looks_like_test(r[1], r[2], r[3])} for r in rows]
    out.sort(key=lambda x: (not x["stopped"], not x["looks_test"], x["name"].lower()))
    return envelope(data=out, meta={"stopped": sum(1 for x in out if x["stopped"]),
                                    "looks_test": sum(1 for x in out if x["looks_test"]),
                                    "total": len(out)})


@router.post("/email-stops")
def set_email_stops(body: EmailStopIn, db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(admin_only)):
    """Stop / turn back on email for several logins at once."""
    changed = _set_stopped(db, body.user_ids, body.paused, user)
    db.commit()
    n = len(changed)
    word = "stopped" if body.paused else "turned back on"
    return envelope(data={"changed": changed, "paused": body.paused},
                    message=f"Emails {word} for {n} login{'s' if n != 1 else ''}" if n else "Nothing changed")


# ------------------------------------------------------------ daily scheduler


@router.get("/scheduler/status")
def scheduler_status(db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(admin_only)):
    """Is the scheduler alive, and what did each job do last time?

    This exists so "the reminders stopped" is answerable in one look instead of
    by reading server logs.
    """
    from datetime import datetime, timedelta, timezone

    from services.scheduler import DEFAULTS, JOBS, last_runs
    from services.scheduler import _flag as job_enabled

    labels = {"timesheet_reminders": "Timesheet due reminders",
              "po_expiry": "Purchase order expiry notices",
              "recurring_invoices": "Recurring invoice drafts",
              "pe_leave_credit": "Monthly leave credit",
              "project_closures": "Close projects after their last working day",
              "employee_separations": "Mark employees Inactive after their last working day",
              "release_reminders": "Planned release reminders (30 / 15 / 5 / 2 / 1 days)",
              "prompt_log_retention": "AI call log retention (keeps cost figures)"}
    runs = last_runs()

    def _stale(entry: dict) -> bool:
        """No run in 48h. Every job is daily, so a two-day silence means the
        worker is not running — which for leave credit means balances are
        quietly drifting, the exact failure this panel exists to surface."""
        stamp = (entry or {}).get("at")
        if not stamp:
            return True
        try:
            when = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            return True
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - when > timedelta(hours=48)

    return envelope(data={
        "jobs": [
            {"job": job, "setting": flag_key,
             "label": labels.get(job, job),
             "last_run": runs.get(job, {}),
             "enabled": job_enabled(flag_key),
             "stale": _stale(runs.get(job, {}))}
            for job, (flag_key, _fn) in JOBS.items()
        ],
        "defaults": DEFAULTS,
    })


@router.get("/backup/status")
def backup_status(user: CurrentUser = Depends(admin_only)):
    """Age and outcome of the last backup, so silent failure is impossible.

    Reads the status file `scripts/backup_karnex.py` writes. Backups that stop
    running are the classic silent disaster: everything looks fine until the
    day you need a restore. `stale` goes true after 48h without a good run.
    """
    import json as _json
    import os as _os
    from datetime import datetime, timezone
    from pathlib import Path

    configured = (_os.getenv("BACKUP_DIR") or "").strip()
    root = Path(__file__).resolve().parents[3]
    candidates = [Path(configured)] if configured else []
    candidates += [root.parent / "KarnexBackups", root / "KarnexBackups"]
    for folder in candidates:
        status_file = folder / "backup-status.json"
        if status_file.is_file():
            try:
                data = _json.loads(status_file.read_text(encoding="utf-8"))
            except Exception as exc:
                return envelope(data={"configured": True, "readable": False,
                                      "error": str(exc)[:120]},
                                message="Backup status file is unreadable")
            age_hours = None
            stamp = data.get("finished_at") or data.get("started_at")
            if stamp:
                try:
                    then = datetime.fromisoformat(stamp)
                    if then.tzinfo is None:
                        then = then.replace(tzinfo=timezone.utc)
                    age_hours = round((datetime.now(timezone.utc) - then).total_seconds() / 3600, 1)
                except Exception:
                    pass
            stale = data.get("ok") is not True or (age_hours is not None and age_hours > 48)
            return envelope(data={
                "configured": True, "readable": True, "folder": str(folder),
                "last": data, "age_hours": age_hours, "stale": stale,
            }, message="Backup status")
    return envelope(
        data={"configured": False, "stale": True,
              "hint": "Schedule backup_karnex.bat daily in Windows Task Scheduler."},
        message="No backup has run yet",
    )


@router.post("/scheduler/run")
def scheduler_run_now(job: str | None = None,
                      db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(admin_only)):
    """Run the daily jobs immediately (all, or one by name).

    Safe to press repeatedly: every message the jobs send carries a milestone
    dedupe key, so a forced run cannot re-send anything already sent.
    """
    from services.scheduler import JOBS, run_due_jobs

    if job and job not in JOBS:
        raise HTTPException(status_code=404, detail=f"Unknown job '{job}'")
    results = run_due_jobs(force=True, only=job)
    return envelope(data=results, message="Scheduler run complete")


# -------------------------------------------------------- action permissions


class ActionPermissionIn(BaseModel):
    roles: list[str] = Field(default_factory=list)


@router.get("/action-permissions")
def list_action_permissions(db: Session = Depends(get_crm_db),
                            user: CurrentUser = Depends(admin_only)):
    """Which roles may perform each configurable write action. Admin/CEO
    always pass regardless — an empty role list means admins only."""
    from services.action_permissions import effective as ap_effective

    return envelope(data={"actions": ap_effective(db), "all_roles": all_role_names(db)})


@router.put("/action-permissions/{action}")
def save_action_permission(action: str, body: ActionPermissionIn,
                           db: Session = Depends(get_crm_db),
                           user: CurrentUser = Depends(admin_only)):
    from models import ActionPermission
    from services.action_permissions import ACTIONS, invalidate as ap_invalidate

    if action not in ACTIONS:
        raise HTTPException(status_code=404, detail="Unknown action")
    bad = [r for r in body.roles if r not in all_role_names(db)]
    if bad:
        raise HTTPException(status_code=400, detail=f"Unknown role(s): {', '.join(bad)}")
    row = db.execute(
        select(ActionPermission).where(ActionPermission.action == action)
    ).scalars().first()
    if row is None:
        row = ActionPermission(action=action)
        db.add(row)
    row.roles = list(dict.fromkeys(body.roles))
    row.updated_by = user.id
    db.commit()
    ap_invalidate()
    label = ACTIONS[action].label
    who = ", ".join(row.roles) if row.roles else "Admin/CEO only"
    from services.access_audit import record as _audit
    _audit(db, actor=user, action="approval.rule", subject_type="approval", subject_id=action,
           subject_name=label, after={"roles": row.roles}, summary=f"'{label}' → {who}")
    return envelope(data={"action": action, "roles": row.roles},
                    message=f"'{label}' can now be done by: {who}")


@router.delete("/action-permissions/{action}")
def reset_action_permission(action: str, db: Session = Depends(get_crm_db),
                            user: CurrentUser = Depends(admin_only)):
    """Back to the code default (removes the customization row)."""
    from models import ActionPermission
    from services.action_permissions import invalidate as ap_invalidate

    row = db.execute(
        select(ActionPermission).where(ActionPermission.action == action)
    ).scalars().first()
    if row is not None:
        db.delete(row)
        db.commit()
        ap_invalidate()
        from services.access_audit import record as _audit
        _audit(db, actor=user, action="approval.rule", subject_type="approval", subject_id=action,
               subject_name=action, summary=f"'{action}' reset to the default roles")
    return envelope(data={"action": action}, message="Permission reset to default")


# -------------------------------------------------------- organisation settings


class OrgSettingsIn(BaseModel):
    """Bulk upsert: {key: value}. Only known org-settings keys are accepted."""

    values: dict[str, str] = Field(default_factory=dict)


@router.get("/org-settings")
def get_org_settings(db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(admin_only)):
    """Company identity, email/link and interview settings with provenance —
    each value says whether it comes from the Settings page, the server
    environment, or the code default."""
    from services.org_settings import KEYS, effective

    return envelope(data={"settings": effective(db), "keys": sorted(KEYS)})


@router.put("/org-settings")
def put_org_settings(body: OrgSettingsIn,
                     db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(admin_only)):
    from models import AppSetting
    from services.org_settings import (
        AUDITED_KEYS, KEYS, audit_changes, invalidate, normalize_value, stored_values, validation_error,
    )

    unknown = [k for k in body.values if k not in KEYS]
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown setting(s): {', '.join(unknown)}")
    values = {k: normalize_value(k, v) for k, v in body.values.items()}
    bad = [err for k, v in values.items() if (err := validation_error(k, v))]
    if bad:
        raise HTTPException(status_code=400, detail="; ".join(bad))
    url = (body.values.get("email.public_base_url") or "").strip()
    if url and not url.lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=400,
                            detail="Public base URL must start with http:// or https://")
    before = stored_values(db, [k for k in values if k in AUDITED_KEYS])
    for key, value in values.items():
        row = db.get(AppSetting, key)
        if row is None:
            if value:
                db.add(AppSetting(key=key, value=value,
                                  description="Organisation setting (Settings page)"))
        elif value:
            row.value = value
        else:
            # Cleared in the UI -> back to the environment/code fallback.
            db.delete(row)
    audit_changes(db, user, before, {k: v for k, v in values.items() if k in AUDITED_KEYS})
    db.commit()
    invalidate()
    return envelope(data={"saved": sorted(body.values)}, message="Organisation settings saved")


class TestEmailIn(BaseModel):
    to: str

    @field_validator("to")
    @classmethod
    def _valid_to(cls, v):
        return _clean_email(v)


@router.post("/org-settings/test-email")
def send_test_email(body: TestEmailIn,
                    db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(admin_only)):
    """Queue a test email through the real outbox so the admin can verify the
    whole chain — settings, sender identity, SMTP — with one click."""
    from services.org_settings import setting

    base = setting("email.public_base_url") or "(no public base URL set)"
    text = render_text(
        "Karnex test email",
        f"This is a test email sent from the Settings page by "
        f"{user.full_name or user.username}. If you can read this, SMTP and the "
        f"email outbox are working. Links currently point at: {base}",
        action_label="Open Karnex" if base.startswith("http") else "",
        action_url=base if base.startswith("http") else "",
    )
    html = render_html(
        "Karnex test email",
        f"This is a test email sent from the Settings page by "
        f"{user.full_name or user.username}. If you can read this, SMTP and the "
        f"email outbox are working. Links currently point at: {base}",
        action_label="Open Karnex" if base.startswith("http") else "",
        action_url=base if base.startswith("http") else "",
    )
    row = queue_email(
        db,
        to_email=body.to,
        to_name="",
        subject="Karnex test email",
        body_text=text,
        body_html=html,
        event="settings.test_email",
        actor=user,
    )
    db.commit()
    if row is None:
        raise HTTPException(status_code=400,
                            detail="Email is disabled in settings — the test was not queued")
    return envelope(
        data={"queued": True, "outbox_id": row.id},
        message=f"Test email queued to {body.to} — check the inbox (and Email Outbox for status)",
    )


# -------------------------------------------------------------- invitations


@router.post("/users/invite")
def invite_user(body: InviteIn,
                db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(admin_only)):
    """Create an account from an email address and send an invitation.

    The account is created with a random unusable password; the invitation
    email carries a set-password link (the existing reset-token flow), so the
    new person chooses their own password and fills their own details. The
    admin only types an email and picks roles.
    """
    from auth_db import create_password_reset

    email = str(body.email).strip().lower()
    full_name = (body.full_name or "").strip() or email.split("@", 1)[0].replace(".", " ").title()
    username = email  # unique, memorable, and what they will type at login

    created = users_svc.create_user(
        db,
        full_name=full_name,
        email=email,
        username=username,
        password=secrets.token_urlsafe(24),  # unusable until they set their own
        legacy_role="hr",
        role_names=body.roles,
        custom_role_ids=body.custom_roles,
    )
    uid = int(created["id"])
    from services.access_audit import record as _audit, snapshot as _snapshot
    _audit(db, actor=user, action="user.invited", target_user_id=uid, after=_snapshot(db, uid),
           summary=f"Invited {email}")

    # Set-password link via the existing single-use reset-token flow, but with
    # a longer window than a forgot-password (the invitee may open it tomorrow).
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    expires_at = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    create_password_reset(users_svc._legacy_db_target(), uid, token_hash, expires_at)

    base = app_url("") or ""
    link = f"{base}/?reset_token={token}" if base else f"/?reset_token={token}"
    roles_txt = ", ".join([*created["roles"], *created.get("custom_roles", [])]).replace("_", " ") or "none"
    title = "You're invited to Karnex"
    message = (
        f"{user.full_name or user.username} invited you to the Karnex application "
        f"with the role(s): {roles_txt}. Set your password to activate your account; "
        f"the link works for 7 days. After signing in you can complete your own profile."
    )
    text = render_text(title, message, action_label="Set your password", action_url=link)
    html = render_html(title, message, action_label="Set your password", action_url=link)
    queue_email(
        db,
        to_email=email,
        to_name=full_name,
        subject="Invitation to Karnex — set your password",
        body_text=text,
        body_html=html,
        event="user.invited",
        actor=user,
        dedupe_key=f"user.invited:{uid}:{token_hash[:12]}",
    )
    db.commit()
    return envelope(
        data={**created, "invited": True},
        message=f"Invitation sent to {email} (roles: {roles_txt})",
    )
