"""Self-represented Answer page: e-file an Answer through OneLegal for a person with no attorney.

The user signs in, picks the files and presses "Find Case". The page then does the whole filing, stopping at three
pop-ups: the filer's contact details and who they are filing for, who to e-serve, and a summary with the
"Submit filing to court" button. Nothing is filed with the court until that button is pressed.

The OneLegal requests all live in ``onelegal_client``; signing in and background work are shared with ``onelegal_page``.
"""
import os
import tkinter as tk
from tkinter import messagebox, ttk

from ScrollableCanvas import ScrollableCanvas
from theme import ScrolledText
from onelegal_page import OneLegalFrame
from onelegal_client import (
    EServiceStep, FilingContext, FilingWorkflow, OrderInfoStep, REVIEW_URL, SELF_REP_CONTACT_FIELDS, SELF_REPRESENTED,
    SkipEServiceStep, SubmitOrderStep, review_problem, review_summary,
)
from self_rep_filing import CANCELLED, FILE_FIELDS, file_documents, filing_summary, load_parties


def _dialog(parent, title):
    top = tk.Toplevel(parent)
    top.title(title)
    body = ttk.Frame(top, padding=12)
    body.pack(fill="both", expand=True)
    top.bind("<Escape>", lambda event: top.destroy())
    return top, body


def _multi_list(parent, labels, row):
    """A list where each click ticks or unticks a line."""
    holder = ttk.Frame(parent)
    holder.grid(column=0, columnspan=2, row=row, sticky="w")
    box = tk.Listbox(holder, selectmode="multiple", exportselection=False, width=70,
                     height=min(max(len(labels), 3), 10))
    box.pack(side="left")
    scroll = ttk.Scrollbar(holder, orient="vertical", command=box.yview)
    scroll.pack(side="left", fill="y")
    box.configure(yscrollcommand=scroll.set)
    for label in labels:
        box.insert(tk.END, label)
    return box


def build_filer_dialog(parent, parties, contact_vars, ask_waiver_owner):
    """Contact details and who the user is filing for. ``result["value"]`` stays None unless OK passes the checks."""
    top, body = _dialog(parent, "Your information")
    result = {"value": None}
    ttk.Label(body, text="Contact information for the self-represented person").grid(
        column=0, columnspan=2, row=0, sticky="w", pady=(0, 6))
    row = 1
    for key, _, label, required in SELF_REP_CONTACT_FIELDS:
        ttk.Label(body, text=label.capitalize() + ("" if required else " (optional)")).grid(
            column=0, row=row, sticky="w", padx=(0, 8), pady=2)
        ttk.Entry(body, textvariable=contact_vars[key], width=40).grid(column=1, row=row, sticky="w", pady=2)
        row += 1
    ttk.Label(body, text="Who are you filing for? (click every name that applies)").grid(
        column=0, columnspan=2, row=row, sticky="w", pady=(10, 4))
    party_list = _multi_list(body, [p.label() for p in parties], row + 1)
    owner_box = None
    if ask_waiver_owner:
        ttk.Label(body, text="Whose fee waiver is Fee Waiver 1?").grid(column=0, row=row + 2, sticky="w", pady=(8, 0))
        owner_box = ttk.Combobox(body, state="readonly", width=40)
        owner_box.grid(column=1, row=row + 2, sticky="w", pady=(8, 0))

        def update_owners(event=None):
            names = [parties[i].label() for i in party_list.curselection()]
            owner_box.configure(values=names)
            if owner_box.get() not in names:
                owner_box.set(names[0] if len(names) == 1 else "")

        party_list.bind("<<ListboxSelect>>", update_owners)
        result["update_owners"] = update_owners
    message = ttk.Label(body, text="", foreground="red")
    message.grid(column=0, columnspan=2, row=row + 3, sticky="w", pady=(6, 0))

    def ok():
        contact = {key: var.get().strip() for key, var in contact_vars.items()}
        chosen = [parties[i] for i in party_list.curselection()]
        blank = [label for key, _, label, required in SELF_REP_CONTACT_FIELDS if required and not contact[key]]
        if blank:
            message.configure(text="Enter the " + ", ".join(blank) + ".")
            return
        if not chosen:
            message.configure(text="Choose who you are filing for.")
            return
        owner = None
        if owner_box is not None:
            owner = next((p for p in chosen if p.label() == owner_box.get()), None)
            if owner is None:
                message.configure(text="Choose whose fee waiver Fee Waiver 1 is.")
                return
        result["value"] = {"contact": contact, "parties": chosen, "waiver_party": owner}
        top.destroy()

    buttons = ttk.Frame(body)
    buttons.grid(column=0, columnspan=2, row=row + 4, sticky="e", pady=(8, 0))
    ttk.Button(buttons, text="Continue", command=ok).pack(side="left", padx=4)
    ttk.Button(buttons, text="Cancel", command=top.destroy).pack(side="left")
    result.update({"party_list": party_list, "owner_box": owner_box, "ok": ok})
    return top, result


def build_eservice_dialog(parent, info):
    """Who to e-serve. ``result["value"]``: None (cancelled), or ``{"recipients": [...], "submitter": bool}``
    (both empty means e-service is skipped)."""
    top, body = _dialog(parent, "E-service")
    result = {"value": None}
    ttk.Label(body, text="Who do you want to e-serve? (click every name that applies)").grid(
        column=0, columnspan=2, row=0, sticky="w", pady=(0, 6))
    recipients = _multi_list(body, [r.label() for r in info.recipients], 1)
    for index, recipient in enumerate(info.recipients):
        if recipient.selected:
            recipients.selection_set(index)
    submitter = tk.BooleanVar(master=top, value=info.submitter_selected)
    if info.has_submitter:
        who = " ".join(w for w in (info.submitter_name, info.submitter_email) if w)
        ttk.Checkbutton(body, text=f"Also send to the person filing: {who}", variable=submitter).grid(
            column=0, columnspan=2, row=2, sticky="w", pady=4)
    message = ttk.Label(body, text="", foreground="red")
    message.grid(column=0, columnspan=2, row=3, sticky="w")

    def ok():
        chosen = [info.recipients[i] for i in recipients.curselection()]
        include = info.has_submitter and bool(submitter.get())
        if not chosen and not include:
            message.configure(text="Choose at least one, or press 'Skip e-service'.")
            return
        result["value"] = {"recipients": chosen, "submitter": include}
        top.destroy()

    def skip():
        result["value"] = {"recipients": [], "submitter": False}
        top.destroy()

    buttons = ttk.Frame(body)
    buttons.grid(column=0, columnspan=2, row=4, sticky="e", pady=(8, 0))
    ttk.Button(buttons, text="Continue", command=ok).pack(side="left", padx=4)
    ttk.Button(buttons, text="Skip e-service", command=skip).pack(side="left", padx=4)
    ttk.Button(buttons, text="Cancel", command=top.destroy).pack(side="left")
    result.update({"recipient_list": recipients, "submitter": submitter, "ok": ok, "skip": skip})
    return top, result


def build_summary_dialog(parent, summary, onelegal_text):
    """The last check before filing. ``result["submit"]`` is True only if "Submit filing to court" was pressed."""
    top, body = _dialog(parent, "Review before filing")
    result = {"submit": False}
    ttk.Label(body, text="This is what is about to be filed with the court:").pack(anchor="w")
    text = ScrolledText(body, wrap=tk.WORD, width=90, height=20)
    text.pack(fill="both", expand=True, pady=6)
    text.insert(tk.END, summary + "\n\nOneLegal's review page says:\n" + onelegal_text)
    text.configure(state="disabled")
    ttk.Label(body, text="Submitting files these documents, serves anyone chosen for e-service and may charge fees. "
                         "It cannot be undone.", wraplength=620).pack(anchor="w")

    def submit():
        result["submit"] = True
        top.destroy()

    buttons = ttk.Frame(body)
    buttons.pack(anchor="e", pady=(8, 0))
    ttk.Button(buttons, text="Submit filing to court", command=submit).pack(side="left", padx=4)
    cancel = ttk.Button(buttons, text="Cancel", command=top.destroy)
    cancel.pack(side="left")
    cancel.focus_set()
    result.update({"text": text, "do_submit": submit})
    return top, result


class SelfRepAnswerFrame(ttk.Frame):
    # Signing in and running slow work off the Tk thread work exactly as on the OneLegal Filing page
    run_in_background = OneLegalFrame.run_in_background
    show_error = OneLegalFrame.show_error
    new_client = OneLegalFrame.new_client
    require_login = OneLegalFrame.require_login
    login = OneLegalFrame.login
    report_efile = OneLegalFrame.report_efile
    choose_file = OneLegalFrame.choose_file

    def __init__(self, parent, controller):
        ttk.Frame.__init__(self, parent)
        self.scroll_canvas = ScrollableCanvas(self, height=600, width=800, layout="grid")
        page = self.scroll_canvas.scrollable_frame
        self.controller = controller
        self.client = None
        self.context = None
        self.busy = False
        self.username = tk.StringVar()
        self.password = tk.StringVar()
        self.case_number = tk.StringVar()
        self.status = tk.StringVar(value="Not logged in")
        self.save_snapshots = tk.BooleanVar(value=True)  # copies of OneLegal's pages, for tracking down problems
        self.file_vars = {key: tk.StringVar() for key, _ in FILE_FIELDS}
        self.contact_vars = {key: tk.StringVar() for key, *_ in SELF_REP_CONTACT_FIELDS}
        self.contact_case = None  # the case the contact boxes were filled in for

        ttk.Label(page, text="Self-Represented Answer").grid(column=0, row=0, padx=10, pady=10)
        box = ttk.Frame(page, relief="groove", padding=6)
        box.grid(column=0, row=1, padx=5, sticky="nw")

        ttk.Label(box, text="OneLegal Email").grid(column=0, row=0, padx=5, pady=(5, 0), sticky="w")
        ttk.Entry(box, textvariable=self.username, width=45).grid(column=0, row=1, padx=5, sticky="ew")
        ttk.Label(box, text="Password").grid(column=1, row=0, padx=5, pady=(5, 0), sticky="w")
        ttk.Entry(box, textvariable=self.password, show="*", width=24).grid(column=1, row=1, padx=5, sticky="ew")
        self.login_button = ttk.Button(box, text="Log in to OneLegal", command=self.login)
        self.login_button.grid(column=2, row=1, padx=5, sticky="ew")

        ttk.Label(box, text="Case Number").grid(column=0, row=2, padx=5, pady=(8, 0), sticky="w")
        ttk.Entry(box, textvariable=self.case_number).grid(column=0, row=3, padx=5, sticky="ew")

        self.upload_buttons = {}
        row = 4
        for key, label in FILE_FIELDS:
            ttk.Label(box, text=label).grid(column=0, columnspan=2, row=row, padx=5, pady=(8, 0), sticky="w")
            ttk.Entry(box, textvariable=self.file_vars[key], state="readonly").grid(
                column=0, columnspan=2, row=row + 1, padx=5, sticky="ew")
            button = ttk.Button(box, text="Upload", command=lambda v=self.file_vars[key]: self.choose_file(v))
            button.grid(column=2, row=row + 1, padx=5, sticky="ew")
            self.upload_buttons[key] = button
            row += 2

        # Beside the case number; it starts the filing with whatever files are chosen below
        self.find_button = ttk.Button(box, text="Find Case", command=self.find_case)
        self.find_button.grid(column=2, row=3, padx=5, sticky="ew")

        ttk.Label(page, textvariable=self.status, wraplength=760).grid(column=0, row=2, padx=10, pady=6, sticky="w")
        self.buttons = [self.login_button, self.find_button, *self.upload_buttons.values()]

    def write_log(self, text):
        """This page has no log box: the status line and pop-ups say what is happening."""

    def wait_for(self, top):
        top.transient(self.winfo_toplevel())
        top.grab_set()
        self.wait_window(top)

    def cancelled(self):
        self.status.set(CANCELLED)

    # -- the filing, one stage per pop-up --------------------------------------------------------

    def find_case(self):
        """Find the case, answer Order Info as Self Represented, then ask who is filing."""
        if self.busy or not self.require_login():
            return
        case_number = self.case_number.get().strip()
        if not case_number:
            messagebox.showerror("Find Case", "Enter the case number first.")
            return
        files = {key: var.get().strip() for key, var in self.file_vars.items()}
        if not files["answer"]:
            messagebox.showerror("Find Case", "Upload the Answer first.")
            return
        missing = [path for path in files.values() if path and not os.path.isfile(path)]
        if missing:
            messagebox.showerror("Find Case", "File not found:\n" + "\n".join(missing))
            return
        context = FilingContext(self.client, case_number)
        context.data["attorney"] = SELF_REPRESENTED

        def work(report):
            FilingWorkflow().run(context, on_step=report)
            FilingWorkflow([OrderInfoStep()]).run(context, on_step=report)
            report("Loading parties...")
            return load_parties(context)

        def done(result):
            self.context = context
            self.ask_filer(context, files, *result)

        self.run_in_background(work, done, "Finding the case...")

    def ask_filer(self, context, files, parties, plaintiffs):
        if self.contact_case != context.case_number:  # never carry one person's details over to another case
            for var in self.contact_vars.values():
                var.set("")
            self.contact_case = context.case_number
        self.status.set(f"Found {context.case_number}")
        top, result = build_filer_dialog(self, parties, self.contact_vars, ask_waiver_owner=bool(files["waiver"]))
        self.wait_for(top)
        answer = result["value"]
        if answer is None:
            self.cancelled()
            return
        context.data.update({
            "filer_attorney": SELF_REPRESENTED, "self_rep_contact": answer["contact"],
            "filing_parties": answer["parties"], "filing_party": answer["parties"][0],
            "as_to_parties": plaintiffs, "as_to": plaintiffs[0], "fee_waiver_party": answer["waiver_party"],
        })
        self.run_in_background(lambda report: file_documents(context, files, report),
                               lambda info: self.ask_eservice(context, files, info), "Uploading documents...")

    def ask_eservice(self, context, files, info):
        self.status.set("Documents added")
        top, result = build_eservice_dialog(self, info)
        self.wait_for(top)
        answer = result["value"]
        if answer is None:
            self.cancelled()
            return
        chosen, submitter = answer["recipients"], answer["submitter"]
        context.data["eservice_recipients"] = {r.recipient_id for r in chosen}
        context.data["eservice_include_submitter"] = submitter
        context.data["eservice_names"] = [r.name for r in chosen] + (
            [info.submitter_name or "the person filing"] if submitter else [])
        step = EServiceStep() if chosen or submitter else SkipEServiceStep()

        def work(report):
            FilingWorkflow([step]).run(context, on_step=report)
            report("Loading the Review page...")
            context.page = context.client.get_page(REVIEW_URL, "JtiOrderReview")
            return context.page

        self.run_in_background(work, lambda page: self.confirm_filing(context, files, page), "Setting up e-service...")

    def confirm_filing(self, context, files, page):
        problem = review_problem(page)
        if problem:
            self.status.set("Not submitted")
            messagebox.showerror("Submit filing", problem)
            return
        self.status.set("Waiting for you to review the filing")
        top, result = build_summary_dialog(self, filing_summary(context, files), review_summary(page))
        self.wait_for(top)
        if not result["submit"]:
            self.cancelled()
            return

        def done(ctx):
            if ctx.data.get("submit_accepted"):
                self.status.set("Submitted - check Orders in OneLegal")
                for var in self.file_vars.values():
                    var.set("")
                messagebox.showinfo("Submitted", "The filing was sent. Check Orders in OneLegal to confirm it was received.")
            else:
                self.status.set("Not filed")
                messagebox.showerror("Submit filing", "OneLegal showed the Review page again, so the order was NOT "
                                                      "filed. Open the draft on the OneLegal website to see why.")

        self.run_in_background(lambda report: FilingWorkflow([SubmitOrderStep()]).run(context, on_step=report), done,
                               "Submitting the filing...")
