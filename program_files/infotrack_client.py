"""InfoTrack case lookup, with no screen code. Used by ``self_rep_streamlit``.

Signs in to InfoTrack (OAuth password grant) and reads a case's title, status, parties and
attorneys. ``case_markdown`` turns the result into text for the page. Nothing here uploads or files anything.
"""
import re
from dataclasses import dataclass, field

import requests

AUTH_URL = "https://auth.infotrack.com/connect/token"
CASE_SEARCH_URL = "https://search.infotrack.com/secure/api/courtfilingla/court/cases"
EXISTING_CASE_URL = "https://search.infotrack.com/secure/api/courtfiling/existing-case"
REQUEST_TIMEOUT = 30  # seconds, for every InfoTrack HTTP call

PLAINTIFF_PARTY_TYPE = "PLAIN"
PARTY_KEYS = ("FullName", "Status", "HasFeeWaiver", "PartyId", "OrganizationName", "FirstName", "LastName",
              "MiddleName", "Address", "Address2", "City", "State", "PostalCode", "Country", "PhoneNumber",
              "EmailAddress")
ATTORNEY_KEYS = ("BarNumber", "CorporateName", "FirstName", "LastName", "MiddleName", "Suffix", "Address", "Address2",
                 "City", "State", "PostalCode", "Country", "PostalBoxNumber", "PhoneNumber", "EmailAddress")


class InfoTrackError(Exception):
    """Something went wrong; the message is fit to show the user."""


class InfoTrackAuthError(InfoTrackError):
    """InfoTrack refused the login, or the saved login has expired."""


@dataclass
class CaseInfo:
    case_number: str = ""
    tracking_id: str = ""
    court_name: str = ""
    case_title: str = ""
    complaint_id: str = ""
    complaint_filed: str = ""
    judgment: str = ""
    plaintiffs: list = field(default_factory=list)
    defendants: list = field(default_factory=list)
    attorneys: list = field(default_factory=list)  # each has "Representing": Plaintiff / Defendant / Former Attorney


def _json(response, what):
    try:
        return response.json()
    except ValueError as e:
        raise InfoTrackError(f"InfoTrack did not return {what}. The site may be down. Try again later.") from e


class InfoTrackClient:
    def __init__(self, headers, session=None):
        self.headers = headers
        self.session = session or requests.Session()

    @classmethod
    def login(cls, username, password, client_id, client_secret, session=None):
        """Sign in and return a client. Raises ``InfoTrackAuthError`` if InfoTrack refuses the login."""
        session = session or requests.Session()
        try:
            response = session.post(AUTH_URL, auth=(client_id, client_secret), timeout=REQUEST_TIMEOUT,
                                    data={"grant_type": "password", "Username": username, "Password": password})
        except requests.RequestException as e:
            raise InfoTrackError("Could not reach InfoTrack. Check your internet connection.") from e
        try:
            token = response.json().get("access_token")
        except (ValueError, AttributeError):
            token = None
        if not token:
            raise InfoTrackAuthError("InfoTrack login failed. Check the email and password.")
        return cls({"Authorization": f"Bearer {token}"}, session)

    def _request(self, method, url, what, **kwargs):
        try:
            response = self.session.request(method, url, headers=self.headers, timeout=REQUEST_TIMEOUT, **kwargs)
        except requests.RequestException as e:
            raise InfoTrackError("Could not reach InfoTrack. Check your internet connection.") from e
        if response.status_code in (401, 403):
            raise InfoTrackAuthError("InfoTrack login has expired. Log in again.")
        return _json(response, what)

    def search_case(self, case_number):
        """Look up a case by number, with no court chosen and return its ``CaseInfo``."""
        number = case_number.strip().upper()
        if not number:
            raise InfoTrackError("Enter the case number first.")
        found = self._request("POST", CASE_SEARCH_URL, "a case search result", data={
            "location": "", "locationName": "", "courtLocationCode": "",
            "caseType": "", "firstName": "", "middleName": "", "lastName": "", "businessName": "",
            "isBusinessOrAgency": "false", "caseNumber": number, "searchType": "Number",
            "isUnlawfulDetainerSearch": "false", "udCaseSearch": "", "courtId": ""})
        cases = found.get("ExistingCases") if isinstance(found, dict) else None
        if not cases:
            raise InfoTrackError("No case was found. Make sure the case number is entered correctly. "
                                 "If it was, the site may just be down. Try again later.")
        raw = self._request("GET", EXISTING_CASE_URL, "the case details", params={
            "apiType": "1", "courtName": "", "caseNumber": cases[0]["CaseNumber"], "state": "CA"})
        return parse_case(raw, cases[0]["CaseTrackingId"], cases[0]["CaseNumber"])


def parse_case(raw, tracking_id, case_number):
    """Turn InfoTrack's existing-case JSON into a ``CaseInfo``."""
    model = raw.get("LaExistingCaseModel") if isinstance(raw, dict) else None
    if not model:
        raise InfoTrackError("InfoTrack returned no details for this case.")
    complaints = model.get("Complaints") or [{}]
    complaint = complaints[0]
    filed = re.search(r"\d{1,2}/\d{1,2}/\d{2,4}", complaint.get("CaseTitle") or "")
    judgments = model.get("CaseJudgments")
    judgment = judgments[0].get("JudgmentTitle", "") if isinstance(judgments, list) and judgments else ""
    info = CaseInfo(case_number=case_number, tracking_id=tracking_id, court_name=model.get("CourtName") or "",
                    case_title=model.get("CaseTitle") or "", complaint_id=complaint.get("Id") or "",
                    complaint_filed=filed.group() if filed else "", judgment=judgment)
    plaintiff_ids = []
    for party in complaint.get("ExistingParties") or []:
        entry = {key: party.get(key) for key in PARTY_KEYS}
        if party.get("PartyTypeId") == PLAINTIFF_PARTY_TYPE:
            info.plaintiffs.append(entry)
            plaintiff_ids.append(party.get("PartyId"))
        else:
            info.defendants.append(entry)
    for attorney in model.get("ExistingAttorneys") or []:
        entry = {key: attorney.get(key) for key in ATTORNEY_KEYS}
        represented = attorney.get("RepresentingPartiesIds")
        if represented is None:
            entry["Representing"] = "Former Attorney"
        elif any(party_id in plaintiff_ids for party_id in represented):
            entry["Representing"] = "Plaintiff"
        else:
            entry["Representing"] = "Defendant"
        info.attorneys.append(entry)
    return info


# -- text for the page ----------------------------------------------------------------------------------

def _clean(value):
    """A value as text, or "" for the blanks InfoTrack sends (None, "None")."""
    return "" if value in (None, "None") else str(value).strip()


def _join(*parts):
    return " ".join(p for p in (_clean(part) for part in parts) if p)


def _address(entry):
    street = _join(entry.get("Address"), entry.get("Address2"))
    city = _clean(entry.get("City"))
    if not (street and city):
        return ""
    return f"{street}  \n{city}, {_join(entry.get('State'), entry.get('PostalCode'))}"


def _lines(*lines):
    return "  \n".join(line for line in lines if line)


def _contact(entry):
    bits = [f"Phone: {_clean(entry.get('PhoneNumber'))}" if _clean(entry.get("PhoneNumber")) else "",
            f"Email: {_clean(entry.get('EmailAddress'))}" if _clean(entry.get("EmailAddress")) else ""]
    return "  ".join(b for b in bits if b)


def case_markdown(case):
    """The case as markdown sections, for the sidebar."""
    sections = [f"**Case Number:**  \n{case.case_number}", f"**Case Title:**  \n{case.case_title}",
                f"**Court Name:**  \n{case.court_name}"]
    if case.complaint_filed:
        sections.append(f"**Complaint Filing Date:**  \n{case.complaint_filed}")
    sections.append(f"**Status:**  \n{case.judgment or 'No judgment on record'}")

    people = []
    for p in case.plaintiffs:
        name, status = _clean(p.get("FullName") or p.get("OrganizationName")), _clean(p.get("Status"))
        people.append(_lines(f"{name}, {status}" if status else name, _address(p), _contact(p)))
    sections.append("**Plaintiffs:**\n\n" + ("\n\n".join(people) or "None listed"))

    people = []
    for d in case.defendants:
        waiver = d.get("HasFeeWaiver")
        people.append(_lines(_clean(d.get("FullName") or d.get("OrganizationName")),
                             f"Status: {_clean(d.get('Status'))}" if _clean(d.get("Status")) else "",
                             _address(d), _contact(d), f"Fee Waiver: {waiver}" if waiver is not None else ""))
    sections.append("**Defendants:**\n\n" + ("\n\n".join(people) or "None listed"))

    people = []
    for a in case.attorneys:
        bar = _clean(a.get("BarNumber"))
        name = _join(a.get("FirstName"), a.get("MiddleName"), a.get("LastName"), a.get("Suffix"))
        people.append(_lines(f"*{a['Representing']}*", _clean(a.get("CorporateName")),
                             name + (f", SBN: {bar}" if bar else ""), _address(a), _contact(a)))
    sections.append("**Attorneys:**\n\n" + ("\n\n".join(people) or "None listed"))
    return "\n\n".join(sections)
