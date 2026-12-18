"""Web version of the Self-Represented Answer page, for office staff, run on their own computer.

Start it with "Start Self-Rep Answer Web.bat" in the project folder. It only listens on this computer: signing in
opens a browser window on the machine running it, and filers' details should not travel over the network.

The same sign-in also logs in to InfoTrack, so the "Add case info to sidebar" button can show the case's details in the sidebar
(``infotrack_client``). Nothing is uploaded or filed through InfoTrack.

The filing itself is ``onelegal_filing`` / ``onelegal_client``, the same code the desktop page uses. Streamlit reruns
this whole script on every click, so where the filing has got to is kept in ``st.session_state.stage``:

    court filing:  start -> finding -> [filer pop-up] -> filing -> ([no fee waiver pop-up]) -> finishing
                   -> [review pop-up] -> submitting
    e-service:     preparing_eservice -> [recipients pop-up] -> sending_eservice -> [review pop-up] -> submitting_eservice

Once the court filing is sent, anything that stops the e-service leads to ``eservice_failed``, where it can be tried
again without filing a second time. "E-serve only" starts at ``preparing_eservice``, for a case filed earlier.
"""
import json
import os
import re
import shutil
import tempfile

import streamlit as st

from onelegal_client import (
    ADD_EFM_URL, FilingContext, FilingWorkflow, OneLegalAuthError, OneLegalClient, OneLegalError, OrderInfoStep,
    SELF_REP_CONTACT_FIELDS, SELF_REPRESENTED, SubmitOrderStep, login_with_browser, review_summary,
)
from onelegal_filing import (
    CANCELLED, COURT_WARNING, ESERVICE_CANCELLED, ESERVICE_WARNING, add_recipient, balance_warning, eservice_summary,
    filing_summary, finish_filing, load_parties, ocr_warning, parties_without_waiver, prepare_eservice,
    send_eservice_choices, upload_documents,
)
from infotrack_client import InfoTrackAuthError, InfoTrackClient, InfoTrackError, case_markdown
from self_rep_filing import FILE_FIELDS, POS_TYPES, already_filed, order_files, proof_of_service_type

FILE_TYPES = ["pdf", "doc", "docx"]
RECIPIENTS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "status_recipients.json")
EMAIL_PATTERN = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def end_filing(kind, text):
    """Leave the current filing: delete its uploaded files and show ``text`` on the main page."""
    job = st.session_state.job
    if job:
        shutil.rmtree(job["folder"], ignore_errors=True)
    st.session_state.job = None
    st.session_state.stage = "start"
    st.session_state.message = (kind, text)


def fail(text):
    """Stop where we are. After the court filing has been sent, keep the files so the e-service can be tried again,
    unless the e-service itself may already have gone."""
    job = st.session_state.job
    if not job or not job.get("court_filed"):
        end_filing("error", text)
        return
    eservice = job.get("eservice_context")
    if eservice and eservice.data.get("submit_sent"):
        end_filing("error", text if job.get("eservice_only") else f"The court filing was sent. {text}")
    else:
        job["error"] = text
        st.session_state.stage = "eservice_failed"
        st.session_state.message = None


def run_stage(label, work):
    """Run one slow part of the filing, showing its progress. A failure stops the filing (see ``fail``)."""
    # Set before starting, so a run that is cut off part way is reported, never silently repeated
    st.session_state.stage = "interrupted"
    try:
        with st.status(label, expanded=True) as box:
            return work(box.write)
    except Exception as e:
        if isinstance(e, OneLegalAuthError):
            st.session_state.client = None
        fail(str(e) if isinstance(e, OneLegalError) else f"Something went wrong: {e}")
    st.rerun()


def go_to(stage):
    st.session_state.stage = stage
    st.rerun()


def cancel_button():
    if st.button("Cancel"):
        if st.session_state.job.get("court_filed"):
            fail(ESERVICE_CANCELLED)
        else:
            end_filing("info", CANCELLED)
        st.rerun()


def infotrack_sign_in(email, password):
    """Log in to InfoTrack with the same email and password. Returns "" or what went wrong."""
    st.session_state.infotrack = None
    st.session_state.case_info = None
    try:
        client_id, client_secret = st.secrets["CLIENT_ID"], st.secrets["CLIENT_SECRET"]
    except (KeyError, FileNotFoundError):
        return "InfoTrack is not set up: add CLIENT_ID and CLIENT_SECRET to .streamlit/secrets.toml."
    try:
        st.session_state.infotrack = InfoTrackClient.login(email, password, client_id, client_secret)
    except InfoTrackError as e:
        return str(e)
    return ""


def sign_in(email, password):
    if not email.strip() or not password:
        st.session_state.message = ("error", "Enter your OneLegal email and password first.")
        return
    # Each attempt starts from nothing, so a site that fails this time is not shown as logged in from an earlier one
    st.session_state.client = None
    # InfoTrack first: it is quick, and does not open a browser window
    problem = infotrack_sign_in(email.strip(), password)
    note = f" {problem} Case search is unavailable." if problem else ""
    progress = st.empty()  # holds the login steps, so they can be cleared when it is over
    try:
        with progress.status("Logging in...", expanded=True) as box:
            session = login_with_browser(email.strip(), password, status=box.write)
            client = OneLegalClient.from_browser_session(session)  # no snapshot_dir: OneLegal's pages are not saved
    except Exception as e:
        st.session_state.message = ("error", str(e) + note)
        return
    finally:
        progress.empty()
    st.session_state.client = client
    try:
        efile = client.check_efile_ca()
    except Exception as e:  # the login worked, so keep it and report the eFile CA problem separately
        st.session_state.message = ("warning", f"Logged in to OneLegal, but eFile CA could not be checked. {e}{note}")
        return
    if efile.connected and problem:
        st.session_state.message = ("warning", f"Logged in to OneLegal and eFile CA.{note}")
    elif efile.connected:
        st.session_state.message = ("success", "Logged in to OneLegal, eFile CA and InfoTrack.")
    else:
        st.session_state.message = ("warning", f"{efile.detail} Go to {ADD_EFM_URL}, connect your account to eFile CA, "
                                               f"then log in here again.{note}")


def search_case(case_number):
    """Look the case up in InfoTrack and keep the result for the sidebar."""
    try:
        with st.spinner("Searching..."):
            st.session_state.case_info = st.session_state.infotrack.search_case(case_number)
        st.session_state.message = None
    except InfoTrackError as e:
        if isinstance(e, InfoTrackAuthError):
            st.session_state.infotrack = None
        st.session_state.case_info = None
        st.session_state.message = ("error", str(e))


def save_upload(folder, key, upload):
    """Write an uploaded file into the filing's folder and return its path."""
    os.makedirs(os.path.join(folder, key), exist_ok=True)  # one folder each: two uploads may share a file name
    path = os.path.join(folder, key, os.path.basename(upload.name))
    with open(path, "wb") as f:
        f.write(upload.getvalue())
    return path


def warn_if_not_ocr(upload):
    warning = ocr_warning(upload.name, upload.getvalue()) if upload is not None else ""
    if warning:
        st.warning(warning)


def load_status_recipients():
    """The saved list of people who can receive the status emails: ``[{"name": ..., "email": ...}]``."""
    try:
        with open(RECIPIENTS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return [{"name": str(r.get("name", "")), "email": str(r.get("email", ""))} for r in data if isinstance(r, dict)]
    except (OSError, ValueError, TypeError):
        return []


def save_status_recipients(rows):
    """Save the edited list, dropping blank rows. Returns "" or what is wrong with it (nothing is saved then)."""
    cleaned = []
    for row in rows:
        name, email = str(row.get("name") or "").strip(), str(row.get("email") or "").strip()
        if not name and not email:
            continue
        if not name or not EMAIL_PATTERN.fullmatch(email):
            return f"Each row needs a name and a valid email address (check \"{name or email}\")."
        cleaned.append({"name": name, "email": email})
    with open(RECIPIENTS_FILE, "w", encoding="utf-8") as f:
        json.dump(cleaned, f, indent=2)
    return ""


def recipient_label(recipient):
    return f'{recipient["name"]} "{recipient["email"]}"'


def start_filing(case_number, uploads, pos_type, eservice_only=False, notify_email=""):
    """Check the form, save the uploaded files where the upload code can read them, and begin: the court filing, or
    with ``eservice_only`` just the e-service. ``notify_email`` receives the status emails instead of the logged-in
    user ("" keeps the logged-in user)."""
    if st.session_state.client is None:
        st.session_state.message = ("error", "Log in to OneLegal first.")
    elif not case_number.strip():
        st.session_state.message = ("error", "Enter the case number first.")
    elif uploads["answer"] is None:
        st.session_state.message = ("error", "Upload the Answer first.")
    elif uploads["pos"] is not None and pos_type is None:
        st.session_state.message = ("error", "Choose what the Proof of Service should be filed as.")
    else:
        folder = tempfile.mkdtemp(prefix="selfrep_")
        files = {}
        for key, upload in uploads.items():
            files[key] = save_upload(folder, key, upload) if upload is not None else ""
        if eservice_only:
            context = already_filed(st.session_state.client, case_number.strip())
        else:
            context = FilingContext(st.session_state.client, case_number.strip())
            context.data.update({"attorney": SELF_REPRESENTED})
        context.data["notify_email"] = notify_email
        st.session_state.filing_count += 1
        st.session_state.job = {"id": st.session_state.filing_count, "context": context, "files": order_files(files, pos_type),
                                "folder": folder, "eservice_only": eservice_only, "court_filed": eservice_only}
        st.session_state.message = None
        st.session_state.stage = "preparing_eservice" if eservice_only else "finding"


# -- the pop-ups --------------------------------------------------------------------------------------

@st.dialog("Your information", width="large", dismissible=False)
def filer_dialog(job):
    parties = job["parties"]
    st.write("Contact information for the self-represented person")
    contact = {}
    for key, _, label, required in SELF_REP_CONTACT_FIELDS:
        contact[key] = st.text_input(label.capitalize() + ("" if required else " (optional)"),
                                     key=f"{key}_{job['id']}").strip()

    def name(index):
        return parties[index].label()

    chosen = st.multiselect("Who are you filing for?", range(len(parties)), format_func=name,
                            key=f"parties_{job['id']}")
    true_names = {}
    for i in chosen:
        if st.checkbox(f"{parties[i].name} was erroneously sued as this name", key=f"erroneous_{job['id']}_{i}"):
            true_names[i] = st.text_input(f"True name of the party sued as {parties[i].name}",
                                          key=f"true_name_{job['id']}_{i}").strip()
    owner = None
    if job["files"]["waiver"]:
        owner = st.selectbox("Whose fee waiver is Fee Waiver 1?", chosen, index=0 if len(chosen) == 1 else None,
                             format_func=name, key=f"owner_{job['id']}")
    if st.button("Continue", type="primary"):
        blank = [label for key, _, label, required in SELF_REP_CONTACT_FIELDS if required and not contact[key]]
        if blank:
            st.error("Enter the " + ", ".join(blank) + ".")
        elif not chosen:
            st.error("Choose who you are filing for.")
        elif job["files"]["waiver"] and owner is None:
            st.error("Choose whose fee waiver Fee Waiver 1 is.")
        elif not all(true_names.values()):
            st.error("Enter the true name of each party who was erroneously sued.")
        else:
            filing_for = [parties[i] for i in chosen]
            job["context"].data.update({
                "filer_attorney": SELF_REPRESENTED, "self_rep_contact": contact,
                "filing_parties": filing_for, "filing_party": filing_for[0],
                "as_to_parties": job["plaintiffs"], "as_to": job["plaintiffs"][0],
                "fee_waiver_party": parties[owner] if owner is not None else None,
            })
            if true_names:
                job["context"].data["erroneously_sued"] = [(parties[i], n) for i, n in true_names.items()]
            go_to("filing")
    cancel_button()


@st.dialog("No fee waiver", width="large", dismissible=False)
def waiver_dialog(job):
    parties = job["missing_waiver"]
    names = ", ".join(p.name for p in parties)
    st.warning(f"OneLegal has no fee waiver on file for {names}, and no Fee Waiver 1 was uploaded. "
               "You may be charged court fees.")
    upload = st.file_uploader("Upload FW-1", type=FILE_TYPES, key=f"late_waiver_{job['id']}")
    warn_if_not_ocr(upload)
    owner = st.selectbox("Whose fee waiver is it?", range(len(parties)), index=0 if len(parties) == 1 else None,
                         format_func=lambda i: parties[i].label(), key=f"late_owner_{job['id']}")
    if st.button("Continue with FW-1", type="primary"):
        if upload is None:
            st.error("Upload the FW-1 first.")
        elif owner is None:
            st.error("Choose whose fee waiver it is.")
        else:
            job["files"]["waiver"] = save_upload(job["folder"], "waiver", upload)
            job["context"].data["fee_waiver_party"] = parties[owner]
            go_to("finishing")
    if st.button("Continue without a fee waiver"):
        go_to("finishing")
    cancel_button()


@st.dialog("E-service", width="large", dismissible=False)
def eservice_dialog(job):
    info = job["eservice_info"]
    if not job.get("eservice_only"):
        st.success("The court filing was sent. Now set up the e-service.")
    st.write("Who do you want to e-serve?")
    key = f"{job['id']}_{job['eservice_tries']}"
    # Keyed by recipient, so ticks stay on the right people when someone new is added
    chosen = [r for r in info.recipients
              if st.checkbox(r.label(), value=r.selected, key=f"serve_{key}_{r.recipient_id}")]
    submitter = False
    if info.has_submitter:
        who = " ".join(w for w in (info.submitter_name, info.submitter_email) if w)
        submitter = st.checkbox(f"Also send to the person filing: {who}", value=info.submitter_selected,
                                key=f"submitter_{key}")
    added = job.get("added", 0)  # part of the boxes' keys, so they empty after each addition
    with st.expander("Add a new email address"):
        new_name = st.text_input("Name", key=f"new_name_{key}_{added}")
        new_email = st.text_input("Email address", key=f"new_email_{key}_{added}")
        if st.button("Add recipient"):
            try:
                with st.spinner("Adding..."):
                    job["eservice_info"], _ = add_recipient(job["eservice_context"], new_name, new_email)
            except Exception as e:  # shown here; the rest of the e-service carries on
                st.error(str(e))
            else:
                job["added"] = added + 1
                st.rerun()
    if st.button("Continue", type="primary"):
        if chosen or submitter:
            job["choices"] = (chosen, submitter)
            go_to("sending_eservice")
        st.error("Choose at least one.")
    cancel_button()


@st.dialog("Review before submitting", width="large", dismissible=False)
def review_dialog(job, context, warning, button, next_stage):
    st.write("This is what is about to be submitted:")
    st.text(job["summary"])
    with st.expander("What OneLegal's review page says"):
        st.text(job["onelegal_text"])
    st.warning(warning)
    balance = balance_warning(context)
    if balance and job.get("confirm_balance") == next_stage:  # the final warning, after the button was pressed once
        st.error(f"{balance}\n\nSubmit anyway?")
        if st.button("Yes, submit anyway", type="primary"):
            go_to(next_stage)
    elif st.button(button, type="primary"):
        if balance:
            job["confirm_balance"] = next_stage
            st.rerun()
        go_to(next_stage)
    cancel_button()


# -- the page -----------------------------------------------------------------------------------------

st.set_page_config(page_title="Self-Represented Answer", initial_sidebar_state="expanded")
for name, default in (("client", None), ("stage", "start"), ("job", None), ("message", None),
                      ("filing_count", 0), ("upload_round", 0), ("infotrack", None), ("case_info", None),
                      ("recipients_round", 0)):
    st.session_state.setdefault(name, default)

if st.session_state.stage == "interrupted":
    fail("The last step was interrupted. Check Drafts and Orders in OneLegal before starting again.")
busy = st.session_state.stage != "start"
can_log_in = st.session_state.stage in ("start", "eservice_failed")

st.title("Self-Represented Answer")

with st.form("login"):
    email = st.text_input("OneLegal Email")
    password = st.text_input("Password", type="password")
    log_in = st.form_submit_button("Log In", disabled=not can_log_in)
if log_in:
    sign_in(email, password)
logged_in = [site for site, client in (("OneLegal", st.session_state.client), ("InfoTrack", st.session_state.infotrack))
             if client]
st.caption("Logged in to " + " and ".join(logged_in) if logged_in else "Not logged in")

case_number = st.text_input("Case Number", disabled=busy)
search_col, search_note = st.columns([2, 3], vertical_alignment="center")
if search_col.button("Add case info to sidebar", disabled=busy or st.session_state.infotrack is None):
    search_case(case_number)
if st.session_state.infotrack is None:
    search_note.caption("Log in to InfoTrack to use this.")
with st.sidebar:
    st.header("Case Info")
    if st.session_state.case_info:
        st.markdown(case_markdown(st.session_state.case_info))
    else:
        st.caption("Enter a case number and press Add case info to sidebar.")
uploads = {key: st.file_uploader(label, type=FILE_TYPES, key=f"{key}_{st.session_state.upload_round}", disabled=busy)
           for key, label in FILE_FIELDS}
for upload in uploads.values():
    warn_if_not_ocr(upload)
pos, pos_type = uploads["pos"], None
if pos is not None:
    pos_type = proof_of_service_type(pos.name)
    if pos_type:
        st.caption(f"Will be filed as: {pos_type.text}")
    else:
        names = [t.text for t in POS_TYPES]
        picked = st.radio("What should the Proof of Service be filed as?", names, index=None, key=f"pos_type_{pos.name}",
                          disabled=busy)
        pos_type = POS_TYPES[names.index(picked)] if picked else None
recipients = load_status_recipients()
chosen_recipient = st.selectbox("Send status emails to", recipients, index=None, format_func=recipient_label,
                                placeholder="Logged-in user (default)", disabled=busy,
                                help="For the filing and the e-service. Leave empty to use the logged-in user's email.")
with st.expander("Edit status email list", expanded=False):
    edited = st.data_editor(recipients or [{"name": "", "email": ""}], num_rows="dynamic", hide_index=True,
                            use_container_width=True, disabled=busy, key=f"recipients_editor_{st.session_state.recipients_round}",
                            column_config={"name": st.column_config.TextColumn("Name"),
                                           "email": st.column_config.TextColumn("Email")})
    if st.button("Save list", disabled=busy):
        problem = save_status_recipients(edited.to_dict("records") if hasattr(edited, "to_dict") else edited)
        if problem:
            st.error(problem)
        else:
            st.session_state.recipients_round += 1  # reloads the editor from the saved file
            st.rerun()
notify_email = chosen_recipient["email"] if chosen_recipient else ""
find_case = st.button("File docs", type="primary", disabled=busy)
eserve_only = st.button("E-serve only", disabled=busy)
st.caption("E-serve only is for a case already filed with the court. It files nothing, and sends the Answer, Demand for "
           "Jury Trial and Proof of Service uploaded above.")
if find_case or eserve_only:
    start_filing(case_number, uploads, pos_type, eservice_only=eserve_only, notify_email=notify_email)
    if st.session_state.stage != "start":
        st.rerun()  # redraw with everything above locked while the filing runs

if st.session_state.message:
    kind, text = st.session_state.message
    getattr(st, kind)(text)

stage, job = st.session_state.stage, st.session_state.job

if stage == "finding":
    def find(report):
        context = job["context"]
        FilingWorkflow().run(context, on_step=report)
        FilingWorkflow([OrderInfoStep()]).run(context, on_step=report)
        report("Loading parties...")
        return load_parties(context)

    job["parties"], job["plaintiffs"] = run_stage("Finding the case...", find)
    go_to("filer")

elif stage == "filer":
    filer_dialog(job)

elif stage == "filing":
    run_stage("Uploading documents...", lambda report: upload_documents(job["context"], job["files"], report))
    job["missing_waiver"] = parties_without_waiver(job["context"], job["files"])
    go_to("waiver" if job["missing_waiver"] else "finishing")

elif stage == "waiver":
    waiver_dialog(job)

elif stage == "finishing":
    run_stage("Finishing the filing...", lambda report: finish_filing(job["context"], job["files"], report))
    job["summary"] = filing_summary(job["context"], job["files"])
    job["onelegal_text"] = review_summary(job["context"].page)
    go_to("review")

elif stage == "review":
    review_dialog(job, job["context"], COURT_WARNING, "Submit filing to court", "submitting")

elif stage == "submitting":
    context = run_stage("Submitting the filing...",
                        lambda report: FilingWorkflow([SubmitOrderStep()]).run(job["context"], on_step=report))
    if context.data.get("submit_accepted"):
        job["court_filed"] = True
        st.session_state.upload_round += 1  # empties the file boxes, so the same filing is not sent twice
        go_to("preparing_eservice")
    end_filing("error", "OneLegal showed the Review page again, so the order was NOT filed. Open the draft on the "
                        "OneLegal website to see why.")
    st.rerun()

elif stage == "preparing_eservice":
    job.pop("eservice_context", None)
    job["eservice_tries"] = job.get("eservice_tries", 0) + 1
    job["eservice_context"], job["eservice_info"] = run_stage(
        "Setting up the e-service..." if job.get("eservice_only") else "Court filing sent. Setting up the e-service...",
        lambda report: prepare_eservice(job["context"], st.session_state.client, job["files"], report))
    go_to("eservice")

elif stage == "eservice":
    eservice_dialog(job)

elif stage == "sending_eservice":
    context = job["eservice_context"]
    run_stage("Setting up the e-service...",
              lambda report: send_eservice_choices(context, job["eservice_info"], *job["choices"], report))
    job["summary"] = eservice_summary(context, job["files"])
    job["onelegal_text"] = review_summary(context.page)
    go_to("eservice_review")

elif stage == "eservice_review":
    review_dialog(job, job["eservice_context"], ESERVICE_WARNING, "Submit e-service", "submitting_eservice")

elif stage == "submitting_eservice":
    context = run_stage("Submitting the e-service...", lambda report: FilingWorkflow([SubmitOrderStep()]).run(
        job["eservice_context"], on_step=report))
    if context.data.get("submit_accepted"):
        if job.get("eservice_only"):
            sent = f"The e-service for {context.case_number} was sent."
            st.session_state.upload_round += 1
        else:
            sent = f"The court filing and the e-service for {context.case_number} were sent."
        end_filing("success", f"{sent} Check Orders in OneLegal to confirm receipt.")
    else:
        fail("OneLegal showed the Review page again, so the e-service was NOT sent.")
    st.rerun()

elif stage == "eservice_failed":
    case, only = job["context"].case_number, job.get("eservice_only")
    what = (f"The e-service for {case} was not sent." if only
            else f"The court filing for {case} was sent, but the e-service was not.")
    st.error(f"{what}\n\n{job['error']}")
    if st.button("Try e-service again", type="primary"):
        if st.session_state.client is None:
            st.warning("Log in to OneLegal first.")
        else:
            go_to("preparing_eservice")
    if st.button("Close without e-serving"):
        end_filing("warning", f"The e-service for {case} was NOT sent." if only
                   else f"The court filing for {case} was sent. It was NOT e-served.")
        st.rerun()
