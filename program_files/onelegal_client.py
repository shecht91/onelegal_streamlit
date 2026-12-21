"""OneLegal e-filing client (no GUI code, so it can be tested without a window).

The flow, mirroring the other integrations:

  1. ``login_with_browser`` signs in at onelegal.com with Selenium and hands back the browser's cookies (and user agent).
  2. ``OneLegalClient`` puts those cookies in a ``requests`` session and checks that the
     account is connected to eFile CA (``check_efile_ca``).
  3. ``find_case`` searches the case number and keeps the ``MatterId`` / ``MatterCaseId``;
     ``start_filing_order`` opens the first filing page with them.
  4. ``FilingWorkflow`` runs an ordered list of ``WorkflowStep`` objects, each of which fetches or submits one page.

I have not verified how eFile CA's NOT-connected state looks on AddEfm (the connected state, "Access Granted.", was seen on a
    real page; anything else in the eFileCA row is treated as not connected), and whether ``start_filing_order``
    is redirected to ``AddEfm`` when it is not connected.
"""
import json
import mimetypes
import os
import re
import shutil
import sys
import time
from email.utils import formatdate
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

PLATFORM_HOST = "platform.onelegal.com"
LOGIN_HOST = "idp.onelegal.com"
PLATFORM_URL = f"https://{PLATFORM_HOST}/"
ADD_EFM_URL = f"https://{PLATFORM_HOST}/AddEfm"
CASE_SEARCH_URL = f"https://{PLATFORM_HOST}/Autocomplete/ServerFiltering_GetCases"
CASE_LOOKUP_URL = f"https://{PLATFORM_HOST}/JtiOrderCaseSearch/GetCase"
CASE_COURT_SEARCH_URL = f"https://{PLATFORM_HOST}/JtiOrderCaseSearch"
CASE_LIST_URL = f"https://{PLATFORM_HOST}/JtiOrderCaseSearch/GetCaseList"
COURT_INFO_URL = f"https://{PLATFORM_HOST}/CourtInfo/"
START_FILING_URL = f"https://{PLATFORM_HOST}/CreateOrder/Filing"
DEFAULT_COURT = "Los Angeles County, Superior Court of California"
DEFAULT_CASE_CATEGORY = "Civil Limited"  # unlawful detainers are limited civil cases
UNLIMITED_CASE_CATEGORY = "Civil Unlimited"
# The letters after the year in a Los Angeles case number say which courthouse (26STUD11584 -> Stanley Mosk).
# OneLegal lists each courthouse as "City, street address (district)".
# The two letters are the "court location" part of the case number (YY LL CC #####, LASC's case number schematic), and the
# text is a part of the courthouse's line in OneLegal's list. Locations OneLegal does not list are left out.
COURT_LOCATION_BY_PREFIX = {
    "AH": "Alhambra", "AV": "Lancaster", "BF": "Bellflower", "BH": "Beverly Hills", "BB": "Burbank", "CH": "Chatsworth",
    "CM": "Compton", "CW": "600 S. Commonwealth", "DW": "Downey", "EM": "El Monte", "GD": "Glendale",
    "HW": "5925 Hollywood", "IW": "Inglewood", "LB": "Long Beach", "NW": "Norwalk", "PD": "Pasadena",
    "PN": "Pomona", "PS": "Pomona", "SM": "Santa Monica", "SS": "312 N. Spring", "ST": "111 N. Hill",
    "TR": "Torrance", "VE": "Van Nuys", "VW": "Van Nuys", "WC": "West Covina", "WH": "Whittier"}
ORDER_INFO_URL = f"https://{PLATFORM_HOST}/JtiOrderInfo"
START_FILING_ORDER_URL = f"https://{PLATFORM_HOST}/MatterSubsequentFiling/StartFilingOrder"
START_ESERVICE_ORDER_URL = f"https://{PLATFORM_HOST}/MatterSubsequentFiling/StartEServiceOrder"
DOCUMENT_TYPES_URL = f"https://{PLATFORM_HOST}/JtiOrderDocumentAdd/GetDocumentTypes"
DOCUMENT_DETAILS_URL = f"https://{PLATFORM_HOST}/JtiOrderDocumentAdd/GetDocumentDetails"
PARTICIPANTS_URL = f"https://{PLATFORM_HOST}/DocumentMetaData/GetParticipantsPagination"
DOCUMENTS_URL = f"https://{PLATFORM_HOST}/JtiOrderDocuments"
FILER_INFO_URL = f"https://{PLATFORM_HOST}/JtiOrderFilerInfo"
PARTY_EDIT_URL = f"https://{PLATFORM_HOST}/JtiOrderFilerInfo/AdditionalInfoTagsInit"
PARTY_EDIT_SAVE_URL = f"https://{PLATFORM_HOST}/JtiOrderFilerInfo/AdditionalInfoTagsSave"
PARTY_EDIT_FILE_URL = f"https://{PLATFORM_HOST}/JtiOrderFilerInfo/SaveFile"
ESERVICE_URL = f"https://{PLATFORM_HOST}/OrderEService"
ESERVICE_CONTINUE_URL = f"https://{PLATFORM_HOST}/OrderEService/Continue"
ESERVICE_SKIP_URL = f"https://{PLATFORM_HOST}/OrderEService/Skip"
ESERVICE_ADD_URL = f"https://{PLATFORM_HOST}/OrderEService/ServiceRecipient_Create"  # the eService list's ADD NEW RECORD
REVIEW_URL = f"https://{PLATFORM_HOST}/JtiOrderReview"
REVIEW_SUBMIT_URL = f"https://{PLATFORM_HOST}/JtiOrderReview/Submit"
FEES_TYPES_URL = f"https://{PLATFORM_HOST}/DocumentMetaData/GetFeesTypes"
FEES_TYPE_DETAILS_URL = f"https://{PLATFORM_HOST}/DocumentMetaData/GetFeesTypeDetails"
SAVE_FILE_URL = f"https://{PLATFORM_HOST}/JtiOrderDocuments/SaveFile"
SAS_TOKEN_URL = f"https://{PLATFORM_HOST}/SasToken/Get"  # hands out a one-file Azure upload address
FILING_ATTORNEYS_URL = f"https://{PLATFORM_HOST}/JtiFilingAttorney/GetAttorneys"  # feeds the Order Info page's attorney dropdown

FIRM_CONTACTS_URL = f"https://{PLATFORM_HOST}/Autocomplete/ServerFiltering_GetOldbContacts"  # the Email Notifications box

# The Order Info page's "Firm Location" dropdown
FIRM_LOCATIONS_URL =f"https://{PLATFORM_HOST}/Profile/GetCustomerLocationsWithAddress"

REQUEST_TIMEOUT = 30  # seconds, for every OneLegal HTTP call (same as InfoTrack)
LOGIN_TIMEOUT = 180   # seconds to finish the browser login (OneLegal can be slow)

# The AddEfm page lists every e-filing provider in a status table (rows of "EFM Name" | "Status"). Seen when
# connected: the row "eFileCA" | "Access Granted." (other providers, e.g. eFile Nevada, show "Register an existing
# account or create a new account." and must not be mistaken for it).
EFILE_CA_NAME = "efileca"
EFILE_GRANTED_TEXT = "access granted"


class OneLegalError(Exception):
    """Base class: the message is written to be shown to the user."""


class OneLegalLoginError(OneLegalError):
    """The browser login did not reach the OneLegal platform."""


class OneLegalAuthError(OneLegalError):
    """OneLegal answered with its login page: the session is missing or expired."""


class EfileCANotConnectedError(OneLegalError):
    """The OneLegal account is not signed in to / connected to eFile CA."""


class CaseNotFoundError(OneLegalError):
    pass


class AmbiguousCaseError(OneLegalError):
    def __init__(self, message, matches):
        super().__init__(message)
        self.matches = matches


class WorkflowError(OneLegalError):
    pass


class AttorneyChoiceError(OneLegalError):
    """No attorney, or more than one, matches the attorney asked for."""

    def __init__(self, message, attorneys=()):
        super().__init__(message)
        self.attorneys = list(attorneys)


def normalize_case_number(case_number):
    """Upper-case, with spaces removed, so "25stud 01234" compares equal to "25STUD01234"."""
    return re.sub(r"\s+", "", str(case_number or "")).upper()


# ---------------------------------------------------------------------------
# Step 1: browser login
# ---------------------------------------------------------------------------

@dataclass
class BrowserSession:
    cookies: list  # Selenium cookie dicts (name, value, domain, path, secure, ...)
    user_agent: str = ""


def _server_driver(webdriver):
    """The hidden Chromium on a Linux server such as Streamlit Community Cloud (installed through ``packages.txt``).
    None when this is not such a machine. Selenium's own downloaded driver does not run there."""
    browser, driver = shutil.which("chromium"), shutil.which("chromedriver")
    if not (sys.platform.startswith("linux") and browser and driver):
        return None
    from selenium.webdriver.chrome.service import Service
    options = webdriver.ChromeOptions()
    options.binary_location = browser
    # No screen, runs in a container. A full-size window: in the small default one, the login page's footer covers
    # the Continue button.
    for argument in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--window-size=1920,1080"):
        options.add_argument(argument)
    return webdriver.Chrome(service=Service(executable_path=driver), options=options)


def _default_driver():
    """On a Linux server, its hidden Chromium; otherwise Edge, falling back to Chrome (the same choice LASCPage makes)."""
    from selenium import webdriver
    server = _server_driver(webdriver)
    if server is not None:
        return server
    chrome_options = webdriver.ChromeOptions()
    edge_options = webdriver.EdgeOptions()
    for option in (chrome_options, edge_options):
        option.add_experimental_option("excludeSwitches", ["enable-logging"])
        option.add_argument("--disable-extensions")
        option.add_argument("--disable-infobars")
    try:
        return webdriver.Edge(options=edge_options)
    except Exception:
        return webdriver.Chrome(options=chrome_options)


def _press_continue(driver):
    """Click the login page's Continue button, even if something on the page is lying over it."""
    from selenium.common.exceptions import ElementClickInterceptedException
    from selenium.webdriver.common.by import By
    button = driver.find_element(By.CSS_SELECTOR, "button[name='Input.Button']")
    try:
        button.click()
    except ElementClickInterceptedException:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'}); arguments[0].click();", button)


def _login_error(driver):
    """The error the login page is showing ("Invalid username or password", "Enter a valid email address"), or ""."""
    from selenium.webdriver.common.by import By
    for element in driver.find_elements(By.CSS_SELECTOR, "[data-testid='login-error'], [data-testid='email-required-error']"):
        if element.is_displayed() and element.text.strip():
            return element.text.strip().splitlines()[0]  # the first line: the page adds a hint about InfoTrack below it
    return ""


def login_with_browser(username, password, driver=None, timeout=LOGIN_TIMEOUT, status=None):
    """Sign in to OneLegal in a real browser window and return its cookies.

    OneLegal's login is two steps on idp.onelegal.com: the email field (id ``username``) and Continue, then the
    password field (id ``password``) and Continue. Each step is waited for, rather than assumed, because the
    password field only appears after the email step. The wait lasts ``timeout`` seconds in total.

    ``driver`` is for tests; normally a new Edge/Chrome window is opened and always closed again.
    ``status`` is an optional ``callable(str)`` for progress messages.
    """
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    if not username or not password:
        raise OneLegalLoginError("Enter your OneLegal email and password first.")
    say = status or (lambda message: None)
    own_driver = driver is None
    deadline = time.monotonic() + timeout

    def remaining():
        return max(1, deadline - time.monotonic())

    try:
        if own_driver:
            driver = _default_driver()
        say("Opening OneLegal...")
        driver.get(PLATFORM_URL)  # redirects to idp.onelegal.com/Account/Login unless a session already exists
        try:
            WebDriverWait(driver, remaining()).until(
                lambda d: urlparse(d.current_url).hostname in (LOGIN_HOST, PLATFORM_HOST))
        except Exception as e:
            raise OneLegalLoginError("OneLegal's login page did not open. Check your internet connection.") from e
        if urlparse(driver.current_url).hostname == LOGIN_HOST:
            say("Entering email...")
            email_field = WebDriverWait(driver, remaining()).until(EC.element_to_be_clickable((By.ID, "username")))
            email_field.send_keys(username)
            _press_continue(driver)
            say("Entering password...")
            def password_or_error(d):  # a bad email is reported by the page at once: do not wait out the timeout
                error = _login_error(d)
                if error:
                    return error
                field = d.find_element(By.ID, "password")
                return field if field.is_displayed() and field.is_enabled() else False
            password_field = WebDriverWait(driver, remaining()).until(password_or_error)
            if isinstance(password_field, str):
                raise OneLegalLoginError(f"OneLegal rejected the login: {password_field}")
            password_field.send_keys(password)
            _press_continue(driver)
            say("Waiting for OneLegal...")
        try:  # signed in, or the login page said why not (a wrong password stays on the page and shows an error)
            outcome = WebDriverWait(driver, remaining()).until(
                lambda d: "ok" if urlparse(d.current_url).hostname == PLATFORM_HOST else _login_error(d))
        except Exception as e:
            raise OneLegalLoginError(
                "OneLegal did not finish signing in. Check the email and password.") from e
        if outcome != "ok":
            raise OneLegalLoginError(f"OneLegal rejected the login: {outcome}")
        cookies = driver.get_cookies()
        if not cookies:
            raise OneLegalLoginError("Signed in, but the browser returned no cookies.")
        try:
            user_agent = driver.execute_script("return navigator.userAgent") or ""
        except Exception:
            user_agent = ""
        return BrowserSession(cookies=cookies, user_agent=user_agent)
    finally:
        if own_driver and driver is not None:
            try:
                driver.quit()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Pages and forms
# ---------------------------------------------------------------------------

@dataclass
class FormData:
    """One HTML form on a page, ready to be submitted with chosen fields changed."""
    action: str
    method: str
    fields: dict
    id: str = ""
    submits: dict = field(default_factory=dict)  # submit buttons by name -> value (a browser sends only the one clicked)

    def with_values(self, **overrides):
        """A copy with some fields set. Field names that contain dots (``Input.Name``) can be passed through
        ``**{"Input.Name": value}``. Unknown names are added, since forms often gain fields from scripts."""
        return FormData(self.action, self.method, {**self.fields, **overrides}, self.id, self.submits)


@dataclass
class FilingPage:
    """One fetched page: the final URL (after redirects), the status and the HTML."""
    url: str
    status: int
    html: str
    label: str = ""

    def soup(self):
        return BeautifulSoup(self.html, "html.parser")

    def title(self):
        title = self.soup().title
        return title.get_text(strip=True) if title else ""

    def text(self):
        return self.soup().get_text(" ", strip=True)

    def error_text(self):
        """Validation / alert messages shown on the page (what OneLegal says when it rejects a form)."""
        soup = self.soup()
        found = []
        for element in soup.select(".field-validation-error, .validation-summary-errors, .alert-danger, .alert-warning"):
            text = " ".join(element.get_text(" ", strip=True).split())
            if text and text not in found:
                found.append(text)
        return "; ".join(found)

    @staticmethod
    def _collect(container):
        """Named inputs, selects and textareas under ``container`` as a browser would submit them (unchecked boxes and
        radios, disabled and nameless fields left out); and the submit buttons by name."""
        fields = {}
        submits = {}
        for element in container.find_all(["input", "select", "textarea"]):
            name = element.get("name")
            if not name or element.has_attr("disabled"):
                continue
            kind = (element.get("type") or "").lower()
            if element.name == "input":
                if kind == "submit":
                    submits[name] = element.get("value", "")
                if kind in ("submit", "button", "image", "reset", "file"):
                    continue
                if kind in ("checkbox", "radio") and not element.has_attr("checked"):
                    continue
                fields[name] = element.get("value", "on" if kind in ("checkbox", "radio") else "")
            elif element.name == "select":
                chosen = element.find("option", selected=True) or element.find("option")
                fields[name] = (chosen.get("value", chosen.get_text(strip=True)) if chosen else "")
            else:
                fields[name] = element.get_text()
        return fields, submits

    def forms(self):
        """Every ``<form>`` on the page as ``FormData``."""
        result = []
        for form in self.soup().find_all("form"):
            fields, submits = self._collect(form)
            result.append(FormData(urljoin(self.url, form.get("action") or self.url),
                                   (form.get("method") or "get").lower(), fields, form.get("id") or "", submits))
        return result

    def all_fields(self):
        """Every submittable field on the page (or HTML fragment), whether or not it is inside a form."""
        return self._collect(self.soup())[0]

    def field_names(self):
        """Names of every input, select and textarea, including unchecked and disabled ones (for diagnostics)."""
        return sorted({e.get("name") for e in self.soup().find_all(["input", "select", "textarea"]) if e.get("name")})

    def form(self, selector=0):
        """A form by position (int) or by its id (str)."""
        forms = self.forms()
        try:
            if isinstance(selector, int):
                return forms[selector]
            return next(form for form in forms if form.id == selector)
        except (IndexError, StopIteration):
            ids = [form.id or f"#{i}" for i, form in enumerate(forms)]
            raise WorkflowError(f"No form {selector!r} on {self.url} (forms found: {ids}).") from None


# ---------------------------------------------------------------------------
# Steps 2-3: the client
# ---------------------------------------------------------------------------

@dataclass
class CaseMatch:
    case_number: str
    matter_id: str
    matter_case_id: str
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class EfileStatus:
    connected: object  # True, False, or None when the page could not be classified
    detail: str = ""


@dataclass
class FilingAttorney:
    contact_id: str
    name: str
    bar_number: str
    location_id: object = None
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def self_represented(self):
        """OneLegal's dropdown uses ContactId 0 for its "Self Represented" entry."""
        return str(self.contact_id) == "0"

    def label(self):
        if self.self_represented:
            return "Self Represented"
        return f"{self.name} (bar {self.bar_number})" if self.bar_number else self.name


# Used when OneLegal's list has no ContactId 0 entry: the page's own rule is "AttorneyId 0 = Self Represented".
SELF_REPRESENTED = FilingAttorney("0", "Self Represented", "")


NEW_ATTORNEY_ID = "new"  # ``FilingAttorney.contact_id`` of an attorney typed in on the page (not in the account's list)


def choose_attorney(attorneys, wanted=""):
    """The attorney matching ``wanted`` (a bar number, or part of the name; blank means "the only one")."""
    wanted = " ".join(str(wanted or "").lower().split())
    if not attorneys:
        raise AttorneyChoiceError("OneLegal lists no attorneys for your account (Firm Contacts).")
    if wanted:
        found = [a for a in attorneys if wanted == a.bar_number.lower() or wanted in a.name.lower()]
    else:
        found = list(attorneys)
    if len(found) == 1:
        return found[0]
    names = "; ".join(a.label() for a in (found or attorneys))
    if not found:
        raise AttorneyChoiceError(f"No attorney matches '{wanted}'. OneLegal offers: {names}", attorneys)
    raise AttorneyChoiceError(f"Type a bar number or more of the name to choose the attorney. Candidates: {names}", found)


# Document types whose name contains this text take a Description (the name of the thing being filed).
DESCRIPTION_MARKER = "(name extension)"


@dataclass
class DocumentType:
    value: str
    text: str

    @property
    def needs_description(self):
        return DESCRIPTION_MARKER in self.text.lower()


@dataclass
class Participant:
    """A party OneLegal lists for the case (from the participants request)."""
    id: str
    name: str
    role: str = ""  # "Plaintiff", "Defendant", or OneLegal's own word when it is neither
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def ids(self):
        """Every id OneLegal gives this party (its own PartyId, and the court system's EfmPartyId), for matching
        against whichever one a form's list uses."""
        return [i for i in (self.id, _pick(self.raw, "EfmPartyId")) if i not in (None, "")]

    @property
    def is_plaintiff(self):
        return self.role == "Plaintiff"

    def label(self):
        return f"{self.name} ({self.role})" if self.role else self.name


@dataclass
class DocumentDetails:
    """OneLegal's answer when a document type is chosen: flags, plus an HTML fragment of extra fields (the filing
    party and similar) that has to be submitted along with the document."""
    show_description: bool
    description_required: bool
    view: FilingPage
    raw: dict = field(default_factory=dict, repr=False)


# Field names actually used when I filed a GetParticipants answer: PartyId, FullName, Role ("Plaintiff"/"Defendant"), RoleCode
# ("PLAIN"/"DEF"), EfmPartyId. ("PartyType" is a number there, so it is deliberately not used.) The other names are
# fallbacks in case OneLegal's answer differs for another kind of filing.
_PARTICIPANT_ID_KEYS = ("PartyId", "Id", "ParticipantId", "Value", "ContactId")
_PARTICIPANT_NAME_KEYS = ("FullName", "PartyDisplayName", "Name", "DisplayName", "PartyName", "Text")
_PARTICIPANT_ROLE_KEYS = ("Role", "RoleCode", "PartyTypeName", "ParticipantType")


_GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


def find_identification_ids(html):
    """Candidate ``identificationId`` values in the fragment OneLegal sends for a chosen document type, best first:
    ids written next to the word "identification", then ids near the participants request, then every other id.
    (The id the participants request needs differs from order to order, so it cannot be a constant.)"""
    found = []

    def add(guid):
        if guid.lower() not in found:
            found.append(guid.lower())

    for match in re.finditer(r"(?i)identification[\w\-\.\[\]]*[\"'\s:=]+[\"']?(" + _GUID + ")", html or ""):
        add(match.group(1))
    for match in re.finditer("GetParticipants", html or ""):
        for guid in re.findall(_GUID, html[max(0, match.start() - 600):match.start() + 600]):
            add(guid)
    for guid in re.findall(_GUID, html or ""):
        add(guid)
    return found


FILED_BY_FILTER = "caseParticipant-all-parties-except-attorney"
PLAINTIFF_FILTER = "caseParticipant-plaintiff"
ATTORNEY_FILTER = "caseParticipant-attorney"
PARTY_SELECT_URL = f"https://{PLATFORM_HOST}/DocumentMetaData/PartySelect"
ATTORNEY_LOOKUP_URL = f"https://{PLATFORM_HOST}/JtiAttorneyLookup/Search"
PARTY_SELECT_SINGLE_URL = f"https://{PLATFORM_HOST}/DocumentMetaData/PartySelectSingle"


def find_party_requests(html):
    """The participants request each grid of the document form makes, as ``{metaDataFilter: identificationId}``.
    OneLegal writes one ``getDocumentType()`` per grid ("Filed By" parties, attorneys, "As To" plaintiffs), each with
    its own filter and id, so the right request for a list is the one with that list's filter."""
    requests_found = {}
    for block in re.finditer(r"metaDataFilter\s*:\s*[\"']([^\"']+)[\"']\s*,\s*identificationId\s*:\s*[\"'](" + _GUID + r")[\"']",
                             html or ""):
        requests_found.setdefault(block.group(1), block.group(2).lower())
    return requests_found


def find_grid_labelled(html, label):
    """The ``identificationId`` of the party grid headed ``label`` ("As To"), or "". Some forms (a Proof of Service)
    ask for both their lists with the same filter, so only the heading tells them apart."""
    blocks = list(re.finditer(r"identificationId\s*:\s*[\"'](" + _GUID + r")[\"']", html or ""))
    for block, following in zip(blocks, blocks[1:] + [None]):
        heading = re.search(r'class="inputLabel">\s*([^<]*?)\s*<', html[block.end():following.start() if following else len(html)])
        if heading and heading.group(1).lower() == label.lower():
            return block.group(1).lower()
    return ""


def find_self_represented_field(html):
    """The field name of the "Are you Self Represented?" check box, or "" when the form has none. Found by its id:
    fields are named by position, and a form can have other check boxes (POS030's are about service)."""
    box = BeautifulSoup(html or "", "html.parser").find("input", id="IS_SELF_REP")
    return box.get("name", "") if box else ""


def single_choice_field(html, identification_id):
    """The name of the radio buttons of a grid that takes only one party, or "" for a grid with check boxes."""
    match = re.search(f"(?i)grid{re.escape(identification_id)}IsSelected", html or "") if identification_id else None
    return match.group(0) if match else ""


# The lead document types the office files, as (name OneLegal shows, its code). A fixed list on purpose: it is not
# loaded from OneLegal (GetDocumentTypes offers ~370 types and I didn't want all of them). A type's code is the value sent as ``DocumentType``.
LEAD_DOCUMENT_TYPES = (
    ('Answer', 'RES010'),
    ('Application and Order (name extension)', 'APP011'),
    ('Brief (name extension)', 'MISC010'),
    ('Claim of Right to Possession and Notice of Hearing', 'PJ120'),
    ('Declaration (name extension)', 'DEC010'),
    ('Demand for Jury Trial', 'TRL020'),
    ('Ex Parte Application (name extension)', 'APP060'),
    ('Ex Parte Proposed Order', 'ORD220'),
    ('Exhibit List', 'TRL030'),
    ('Jury Instructions', 'TRL040'),
    ('Memorandum of Costs (Summary)', 'CST030'),
    ('Motion for Attorney Fees', 'MTN050'),
    ('Motion for Leave to Amend (name extension)', 'MTN170'),
    ('Motion for Order (name extension)', 'MTN210'),
    ('Motion for Reconsideration', 'MTN250'),
    ('Motion for Summary Judgment', 'MTN300'),
    ('Motion in Limine (name extension)', 'MTN350'),
    ('Motion re: (name extension)', 'MTN360'),
    ('Motion to Be Relieved as Counsel', 'MTN400'),
    ('Motion to Bifurcate', 'MTN410'),
    ('Motion to Compel (name extension)', 'MTN430'),
    ('Motion to Compel Further Discovery Responses', 'MTN460'),
    ('Motion to Continue (name extension)', 'MTN490'),
    ('Motion to Continue Trial Date', 'MTN500'),
    ("Motion to Deem RFA's Admitted", 'MTN520'),
    ('Motion to Enforce Settlement', 'MTN550'),
    ('Motion to Extend Discovery Cut-Off Date', 'MTN580'),
    ('Motion to Set Aside/Vacate Default', 'MTN640'),
    ('Motion to Set Aside/Vacate Default and / or Default Judgment', 'MTN650'),
    ('Motion to Set Aside/Vacate Judgment', 'MTN670'),
    ('Motion to Stay Execution', 'MTN690'),
    ('Motion to Tax Costs', 'MTN720'),
    ('Notice of Remote Appearance', 'NTC460'),
    ('Notice of Ruling', 'NTC330'),
    ('Opposition (name extension)', 'SUP030'),
    ('Order (name extension)', 'ORD010'),
    ("Order Granting Attorney's Motion to Be Relieved as Counsel-Civil", 'ORD110'),
    ('Prejudgment Claim of Right to Possession', 'PTY040'),
    ('Request for Hearing About Court Fee Waiver Order (Superior Court)', 'FW006'),
    ('Request for Judicial Notice', 'SUP050'),
    ('Request to Waive Additional Court Fees (Superior Court)', 'FW002'),
    ('Request to Waive Court Fees', 'FW001'),
    ('Special Verdict', 'TRL065'),
    ('Statement of the Case', 'TRL070'),
    ('Stipulation (name extension) - No Order', 'STP010'),
    ('Stipulation and Order (name extension)', 'STP020'),
    ('Stipulation for Judgment', 'STP050'),
    ('Subpoena & Proof of Service', 'POS181'),
    ('Subpoena Duces Tecum and Proof of Service', 'POS182'),
    ('Substitution of Attorney', 'PTY050'),
    ('Trial Brief', 'TRL090'),
    ('Witness List', 'TRL110'),
)


def normalize_role(value):
    """OneLegal/court party codes to 'Plaintiff' / 'Defendant'; other words are kept as they are."""
    text = str(value or "").strip()
    lowered = text.lower()
    if lowered.startswith("plain") or lowered in ("p", "pl"):
        return "Plaintiff"
    if lowered.startswith("def") or lowered in ("d", "df"):
        return "Defendant"
    return text


def _first(record, keys):
    for key in keys:
        value = _pick(record, key)
        if value not in (None, ""):
            return value
    return None


def _pick(record, name):
    """A field of a search result, ignoring upper/lower case of the key (None when absent)."""
    wanted = name.lower()
    for key, value in record.items():
        if str(key).lower() == wanted:
            return value
    return None


class OneLegalClient:
    """A ``requests`` session signed in to OneLegal. Create it from the browser login's result."""

    def __init__(self, session=None, logger=None):
        self.session = session or requests.Session()
        self.logger = logger
        self.current_case = None  # the CaseMatch from the last successful find_case
        self.start_route = ""     # how the last filing was opened (see start_filing_order)
        self.party_to_case = True
        self.lookup_answer = ""   # what the case lookup said when it did not open a filing
        self.efile = None         # the EfileStatus from the last check_efile_ca

    @classmethod
    def from_browser_session(cls, browser_session, **kwargs):
        client = cls(**kwargs)
        client.load_cookies(browser_session)
        return client

    def load_cookies(self, browser_session):
        """Copy the browser's cookies (with their domains, so idp.onelegal.com's stay separate) and use the same
        user agent as the browser that logged in."""
        for cookie in browser_session.cookies:
            self.session.cookies.set(cookie["name"], cookie["value"],
                                     domain=cookie.get("domain") or PLATFORM_HOST,
                                     path=cookie.get("path") or "/")
        if browser_session.user_agent:
            self.session.headers["User-Agent"] = browser_session.user_agent

    # -- plumbing ----------------------------------------------------------

    def _get(self, url, **kwargs):
        kwargs.setdefault("timeout", REQUEST_TIMEOUT)
        return self.session.get(url, **kwargs)

    def _post(self, url, **kwargs):
        kwargs.setdefault("timeout", REQUEST_TIMEOUT)
        return self.session.post(url, **kwargs)

    @staticmethod
    def _went_to_login(response):
        return urlparse(str(response.url)).hostname == LOGIN_HOST

    def _page(self, response, label=""):
        if self._went_to_login(response):
            raise OneLegalAuthError("OneLegal asked for a login. Log in to OneLegal again, then retry.")
        page = FilingPage(str(response.url), response.status_code, response.text, label)
        return page

    # -- eFile CA ----------------------------------------------------------

    @staticmethod
    def efile_ca_status_text(page):
        """The Status cell of the 'eFileCA' row in the AddEfm page's provider table (None when there is no such row)."""
        for row in page.soup().find_all("tr"):
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td", recursive=False)]
            for i, text in enumerate(cells):
                if text.lower() == EFILE_CA_NAME and i + 1 < len(cells):
                    return cells[i + 1]
        return None

    def check_efile_ca(self):
        """Read the eFileCA row on the AddEfm page (where an account is connected to eFile CA).

        ``EfileStatus.connected`` is True when its status is "Access Granted", False for any other status, and None
        when the page has no eFileCA row at all (so the caller should say it could not tell, not assume)."""
        page = self._page(self._get(ADD_EFM_URL), "AddEfm")
        status = self.efile_ca_status_text(page)
        if status is None:
            self.efile = EfileStatus(None, "The OneLegal eFile registration page has no eFileCA entry.")
        elif EFILE_GRANTED_TEXT in status.lower():
            self.efile = EfileStatus(True, f"eFileCA: {status}")
        else:
            self.efile = EfileStatus(False, f"eFileCA is not connected (OneLegal says: {status})")
        return self.efile

    # -- case search -------------------------------------------------------

    @staticmethod
    def case_search_params(case_number):
        """The query exactly as the OneLegal site sends it (a Kendo 'contains' filter on CaseNumber)."""
        return {
            "text": case_number,
            "filter[logic]": "and",
            "filter[filters][0][value]": case_number,
            "filter[filters][0][operator]": "contains",
            "filter[filters][0][field]": "CaseNumber",
            "filter[filters][0][ignoreCase]": "true",
        }

    def search_cases(self, case_number):
        """Every case OneLegal returns for the number, as ``CaseMatch`` objects (those missing an id are skipped)."""
        case_number = str(case_number or "").strip()
        if not case_number:
            raise CaseNotFoundError("Enter a case number first.")
        response = self._get(CASE_SEARCH_URL, params=self.case_search_params(case_number),
                             headers={"Accept": "application/json, text/javascript, */*; q=0.01",
                                      "X-Requested-With": "XMLHttpRequest"})
        if self._went_to_login(response):
            raise OneLegalAuthError("OneLegal asked for a login. Log in to OneLegal again, then retry.")
        try:
            data = response.json()
        except ValueError:
            raise OneLegalAuthError(
                "OneLegal did not answer the case search with data (HTTP %s). Your session has probably "
                "expired: log in to OneLegal again." % response.status_code) from None
        if isinstance(data, dict):
            data = next((v for k, v in data.items() if k.lower() in ("data", "results", "items") and isinstance(v, list)),
                        [])
        matches = []
        for record in data if isinstance(data, list) else []:
            if not isinstance(record, dict):
                continue
            matter_id, matter_case_id = _pick(record, "MatterId"), _pick(record, "MatterCaseId")
            if matter_id in (None, "") or matter_case_id in (None, ""):
                continue
            try:
                if int(matter_id) < 0:
                    continue  # the "Can't find your case? Search by court location" placeholder row
            except (TypeError, ValueError):
                pass
            matches.append(CaseMatch(str(_pick(record, "CaseNumber") or case_number), str(matter_id),
                                     str(matter_case_id), record))
        return matches

    def find_case(self, case_number):
        """The one case for this number, remembered as ``current_case``.

        An exact match (ignoring case and spaces) wins. Without one, a single 'contains' result is accepted, since
        the search is a 'contains'. Several candidates and no exact match raises ``AmbiguousCaseError``."""
        matches = self.search_cases(case_number)
        if not matches:
            raise CaseNotFoundError(
                f"OneLegal has no case matching {case_number}. Check the number")
        wanted = normalize_case_number(case_number)
        exact = [m for m in matches if normalize_case_number(m.case_number) == wanted]
        if len(exact) == 1:
            chosen = exact[0]
        elif not exact and len(matches) == 1:
            chosen = matches[0]
        else:
            candidates = exact or matches
            raise AmbiguousCaseError(
                f"{len(candidates)} OneLegal cases match {case_number}: " + ", ".join(m.case_number for m in candidates),
                candidates)
        self.current_case = chosen
        return chosen

    # -- filing ------------------------------------------------------------

    @staticmethod
    def _start_failed(page):
        """True when OneLegal answered a filing start with its blank "Start a File & Serve Order" page (its way of saying
        "We encountered an unknown error, please re-enter your selections.")."""
        return urlparse(page.url).path.lower().rstrip("/") == "/createorder/filing" or "unknown error" in page.text().lower()

    @staticmethod
    def location_for_case(case_number):
        """The courthouse name that goes with the letters in a Los Angeles case number ("" when unknown)."""
        letters = "".join(ch for ch in str(case_number or "").upper()[2:4] if ch.isalpha())
        return COURT_LOCATION_BY_PREFIX.get(letters, "")

    def _court_info(self, name, data=None):
        """POST to one of the ``/CourtInfo/<name>`` calls the "Search by court location" page makes; its answer as JSON."""
        response = self._post(COURT_INFO_URL + name, data=data or {},
                              headers={"X-Requested-With": "XMLHttpRequest", "Referer": START_FILING_URL})
        try:
            return response.json()
        except ValueError:
            return response.text

    @staticmethod
    def choose_case_category(categories, case_number=""):
        """The name of the case category to search under, from the names OneLegal offers ("" when it offers none).

        A case number with CV after the courthouse letters (26STCV12345) is unlimited civil; anything else is taken to
        be limited. Without the one wanted, the other civil one is used, then any e-filing category at all."""
        wanted = [DEFAULT_CASE_CATEGORY, UNLIMITED_CASE_CATEGORY]
        if str(case_number or "").strip().upper()[4:6] == "CV":
            wanted.reverse()
        for kind in wanted:
            found = next((name for name in categories if kind.lower() in name.lower()), None)
            if found:
                return found
        # "Documents exempt from eFiling" is the paper route, so it is the last resort
        return next((name for name in categories if name.lower().startswith("efile")),
                    categories[0] if categories else "")

    def select_court(self, court, location="", case_number=""):
        """Choose the court and courthouse the way the Start page does (Subsequent Filing, State, California, the court,
        the court location, its code) and let OneLegal remember it (``/CourtInfo/Continue``), then open the case search
        page it names. Raises ``OneLegalError`` naming the choices when the court or location cannot be matched."""
        # The /CourtInfo calls only work inside an order, which opening the Start page begins (without one OneLegal
        # answers them with the Dashboard page).
        self._get(START_FILING_URL)
        self._court_info("SetFilingType", {"filingType": "SubsequentFiling"})
        courts = self._court_info("GetCourts", {"state": "California"})
        if isinstance(courts, str):
            raise OneLegalError("OneLegal answered the court list with a web page instead of data (no order was open).")
        courts = [c if isinstance(c, str) else str(_pick(c, "Name") or _pick(c, "Text") or "") for c in courts]             if isinstance(courts, list) else []
        wanted = " ".join(str(court).lower().split())
        court_name = next((c for c in courts if " ".join(c.lower().split()) == wanted), None)             or next((c for c in courts if wanted in c.lower()), None)
        if court_name is None:
            raise OneLegalError(f"OneLegal's court list has no court like '{court}' ({len(courts)} courts).")
        view = self._court_info("GetLocationView", {"court": court_name})
        by_category = isinstance(view, str) and "_ByCategoryLocation" in view
        category = ""
        if by_category:
            # Some courts (Los Angeles) ask for a case category (eFile: Civil Limited, ...) before the courthouse.
            categories = self._court_info("GetLocationCodesByCourt", {"court": court_name})
            categories = [c for c in categories if isinstance(c, dict)] if isinstance(categories, list) else []
            names = [str(_pick(c, "LocationName") or "") for c in categories]
            category = self.choose_case_category([n for n in names if n], case_number)
            if not category:
                raise OneLegalError(f"{court_name} offers no case category.")
            locations = self._court_info("GetLocationsByLocationName", {"locationName": category})
        else:
            locations = self._court_info("GetLocations", {"court": court_name})
        locations = [r for r in locations if isinstance(r, dict)] if isinstance(locations, list) else []
        names = [str(_pick(r, "CourtLocation") or "") for r in locations]
        chosen = None
        if len(locations) == 1:
            # Taken whatever the case's courthouse is, as the website does: Civil Limited offers only 111 N. Hill
            chosen = locations[0]
        elif location:
            chosen = next((r for r, n in zip(locations, names) if location.lower() in n.lower()), None)
        if chosen is None:
            raise OneLegalError(f"Which courthouse of {court_name}? OneLegal offers: {'; '.join(names) or 'none'}. "
                                f"Searched for '{location}'.")
        if by_category:
            self._court_info("CourtLocation", {"locationName": category, "courtId": _pick(chosen, "CourtId")})
        else:
            codes = self._court_info("GetLocationCodes", {"courtId": _pick(chosen, "CourtId")})
            codes = [c for c in codes if isinstance(c, dict)] if isinstance(codes, list) else []
            if codes:
                self._court_info("CourtCode", {"locationCode": _pick(codes[0], "LocationCode")})
        response = self._post(COURT_INFO_URL + "Continue/", headers={"X-Requested-With": "XMLHttpRequest",
                                                                    "Referer": START_FILING_URL})
        target = response.text.strip().strip('"') if response.status_code == 200 else ""
        if target.startswith("/") or target.startswith("http"):
            self._get(urljoin(PLATFORM_URL, target))

    def start_filing_by_court_search(self, case_number, court="", location=""):
        """Open a filing for a case that is not among the account's matters, the way the "Search by court location" page
        (``/JtiOrderCaseSearch``) does: post the case number to it. Returns the page OneLegal answers with when that is the
        Order Info page (``self.start_route`` is then "court case search"), otherwise None (the answer's text is kept in
        ``self.lookup_answer`` and a copy is saved)."""
        case_number = str(case_number or "").strip().upper()
        try:
            self.select_court(court or DEFAULT_COURT, location or self.location_for_case(case_number), case_number)
        except OneLegalError as e:
            self.lookup_answer = str(e)
            return None
        # The case search page does this in script: GetCaseList finds the court's record, GetCase says whether it is an
        # unlawful detainer that needs the "are you a party" answer, and then the page's form is posted.
        ajax = {"Accept": "application/json, text/javascript, */*; q=0.01", "X-Requested-With": "XMLHttpRequest",
                "Referer": CASE_COURT_SEARCH_URL}
        listed = self._get(CASE_LIST_URL, params={"isCaseNumber": "True", "caseNumber": case_number}, headers=ajax)
        try:
            answer = listed.json()
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            self.lookup_answer = "the court case list did not answer with data"
            return None
        status_code = str(answer.get("StatusCode", "0"))
        record = answer.get("ExactMatch") if isinstance(answer.get("ExactMatch"), dict) else None
        if record is None:
            wanted = normalize_case_number(case_number)
            record = next((r for r in self._records(answer.get("CourtCases"))
                           if normalize_case_number(str(_pick(r, "CaseNumber") or "")) == wanted), None)
        tracking_id = _pick(record, "CaseTrackingId") if record else None
        if tracking_id in (None, ""):
            self.lookup_answer = (f"the court has no record of {case_number} (case list status {status_code}, "
                                  f"{len(self._records(answer.get('CourtCases')))} results)")
            return None
        info = self._get(CASE_LOOKUP_URL, params={"caseTrackingId": tracking_id}, headers=ajax)
        try:
            details = info.json()
        except ValueError:
            details = {}
        details = details if isinstance(details, dict) else {}
        if str(details.get("StatusMessage") or "").strip():
            self.lookup_answer = str(details["StatusMessage"]).strip()
            return None
        is_party = ""
        if (details.get("IsUDCase") and details.get("DisplayUdDisclaimer")) or details.get("IsUdCov19"):
            if not self.party_to_case:
                self.lookup_answer = ("OneLegal asks 'Are you a party or Attorney on this case?' (under penalty of "
                                      "perjury) before it opens an unlawful detainer. Tick the box saying you are, then "
                                      "press File docs again.")
                return None
            is_party = "Yes"
        response = self._post(CASE_COURT_SEARCH_URL, data={"StatusCode": status_code, "EfmCaseTrackingId": tracking_id,
                                                           "IsCaseNumber": "True", "isPartyToCase": is_party},
                              headers={"Referer": CASE_COURT_SEARCH_URL})
        page = self._page(response, "JtiOrderCaseSearch")
        if any(f.id == "JtiOrderInfoForm" for f in page.forms()):
            self.start_route = "court case search"
            return page
        self.lookup_answer = page.error_text() or f"{page.title() or 'a page'} ({page.url})"
        return None

    def start_filing_by_case_lookup(self, case_number, tried_ids=()):
        """The second way to open a filing, used when ``start_filing_order`` is refused: ask OneLegal's case lookup
        (``JtiOrderCaseSearch/GetCase?caseTrackingId=<case number>``) for the case. If it answers with a matter and case id
        that were not tried yet, start the filing with them; otherwise see whether it has left an order open (the Order
        Info page). Returns the Order Info page, or None when neither way worked. ``self.start_route`` says which way."""
        response = self._get(CASE_LOOKUP_URL, params={"caseTrackingId": case_number},
                             headers={"Accept": "application/json, text/javascript, */*; q=0.01",
                                      "X-Requested-With": "XMLHttpRequest"})
        looked_up = self._page(response, "GetCase")
        try:
            answer = response.json()
        except ValueError:
            answer = None
        records = [answer] if isinstance(answer, dict) else self._records(answer)
        records += [r for a in list(records) for r in ([a.get("Data")] if isinstance(a.get("Data"), dict) else [])]
        for record in records:
            ids = (_pick(record, "MatterId"), _pick(record, "MatterCaseId"))
            if all(i not in (None, "") for i in ids) and tuple(str(i) for i in ids) not in tried_ids:
                page = self._page(self._get(START_FILING_ORDER_URL, params={"matterId": ids[0], "matterCaseId": ids[1]}),
                                  "StartFilingOrder")
                if not self._start_failed(page):
                    self.start_route = "case lookup ids"
                    return page
        page = self.get_page(ORDER_INFO_URL, "JtiOrderInfo")
        if any(f.id == "JtiOrderInfoForm" for f in page.forms()):
            self.start_route = "case lookup, open order"
            return page
        self.lookup_answer = " ".join(looked_up.text().split())[:200] or (response.text or "")[:200]
        return None

    def start_filing_order(self, matter_id, matter_case_id, case_number=None):
        """Open the first page of a subsequent filing for the matter and case, and return it as a ``FilingPage``.

        Raises ``OneLegalAuthError`` if OneLegal sends the browser to its login, and ``EfileCANotConnectedError``
        if it sends it to the AddEfm page (the guess for how a missing eFile CA connection shows)."""
        response = self._get(START_FILING_ORDER_URL, params={"matterId": matter_id, "matterCaseId": matter_case_id})
        page = self._page(response, "StartFilingOrder")
        if urlparse(page.url).path.lower().rstrip("/") == "/addefm":
            raise EfileCANotConnectedError(
                "OneLegal sent the filing to its eFile CA connection page. Log in to OneLegal, go to "
                f"{ADD_EFM_URL} and make sure your account is connected to eFile CA, then try again.")
        if page.status >= 400:
            raise OneLegalError(f"OneLegal could not start the filing (HTTP {page.status}).")
        self.start_route = "matter and case ids"
        if self._start_failed(page):
            case = case_number or (self.current_case.case_number if self.current_case else f"matter {matter_id}")
            fallback = self.start_filing_by_case_lookup(case, {(str(matter_id), str(matter_case_id))})
            if fallback is None:
                fallback = self.start_filing_by_court_search(case)
            if fallback is not None:
                return fallback
            raise OneLegalError(
                f"OneLegal found {case} (matter {matter_id}, case {matter_case_id}) but would not open a filing for it: it "
                "showed its blank 'Start a File & Serve Order' page with 'We encountered an unknown error'. The case "
                f"lookup (JtiOrderCaseSearch/GetCase) was tried as well and did not open one either (it answered: "
                f"{self.lookup_answer or 'nothing'}). Cancel any order still open for this case (see Drafts), then press "
                "File docs again.")
        return page

    def start_eservice_order(self, matter_id, matter_case_id):
        """Open the Order Info page of a new e-service only order (nothing is filed with the court)."""
        page = self._page(self._get(START_ESERVICE_ORDER_URL,
                                    params={"matterId": matter_id, "matterCaseId": matter_case_id}),
                          "StartEServiceOrder")
        if page.status >= 400 or not any(f.id == "JtiOrderInfoForm" for f in page.forms()):
            raise OneLegalError(f"OneLegal would not start an e-service order (HTTP {page.status}, "
                                f"{page.error_text() or page.title() or page.url}).")
        return page

    def get_filing_attorneys(self, include_self_represented=False):
        """The attorneys OneLegal offers on the Order Info page's dropdown, as ``FilingAttorney`` objects.

        The dropdown also holds a "Self Represented" entry (ContactId 0); it is left out unless asked for, so that
        searching by name or "the only attorney" never picks it."""
        response = self._get(FILING_ATTORNEYS_URL, headers={"Accept": "application/json, text/javascript, */*; q=0.01",
                                                            "X-Requested-With": "XMLHttpRequest"})
        data = self._records(self._read_json(response, "attorney list"))
        attorneys = []
        for record in data if isinstance(data, list) else []:
            if not isinstance(record, dict):
                continue
            contact_id = _pick(record, "ContactId")
            if contact_id in (None, ""):
                continue
            if str(contact_id) == "0" and not include_self_represented:
                continue
            attorneys.append(FilingAttorney(str(contact_id), str(_pick(record, "FullName") or ""),
                                            str(_pick(record, "BarNumber") or ""), _pick(record, "LocationId"), record))
        return attorneys

    def get_firm_contacts(self, text=""):
        """The firm contacts OneLegal's "Email Notifications" box offers, as ``[{"name": "Last, First", "email": ...}]``.
        ``text`` filters them the way the box does as you type; blank lists everyone."""
        response = self._get(FIRM_CONTACTS_URL, params={"text": text},
                             headers={"Accept": "*/*", "X-Requested-With": "XMLHttpRequest"})
        contacts = []
        for record in self._records(self._read_json(response, "firm contact list")):
            name, email = str(_pick(record, "Name") or "").strip(), str(_pick(record, "EmailAddress") or "").strip()
            if email:
                contacts.append({"name": name or email, "email": email})
        return contacts

    def get_firm_location_ids(self):
        """The ids of the firm's offices, from the Order Info page's "Firm Location" dropdown ([] when it cannot be
        read)."""
        response = self._get(FIRM_LOCATIONS_URL, headers={"Accept": "application/json, text/javascript, */*; q=0.01",
                                                          "X-Requested-With": "XMLHttpRequest"})
        if self._went_to_login(response):
            raise OneLegalAuthError("OneLegal asked for a login. Log in to OneLegal again, then retry.")
        try:
            data = response.json()
        except ValueError:
            return []
        values = (str(_pick(r, "Value") or "") for r in data if isinstance(r, dict)) if isinstance(data, list) else ()
        return [value for value in values if value not in ("", "0")]

    # -- documents page ----------------------------------------------------

    def _read_json(self, response, what):
        """The JSON body of a response; login bounces and HTML answers
        become ``OneLegalAuthError``."""
        if self._went_to_login(response):
            raise OneLegalAuthError("OneLegal asked for a login. Log in to OneLegal again, then retry.")
        try:
            data = response.json()
        except ValueError:
            raise OneLegalAuthError(f"OneLegal did not answer the {what} request with data (HTTP {response.status_code}). "
                                    "Your session has probably expired: log in again.") from None
        return data

    @staticmethod
    def _records(data):
        if isinstance(data, dict):
            data = next((v for k, v in data.items() if k.lower() in ("data", "results", "items") and isinstance(v, list)), [])
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []

    def get_document_types(self, label="Lead Document"):
        """The document types OneLegal offers for this kind of document (``Text`` is what the user sees)."""
        response = self._get(DOCUMENT_TYPES_URL, params={"documentLabel": label},
                             headers={"Accept": "application/json, text/javascript, */*; q=0.01",
                                      "X-Requested-With": "XMLHttpRequest"})
        types = []
        for record in self._records(self._read_json(response, "document types")):
            value, text = _pick(record, "Value"), _pick(record, "Text")
            if value in (None, "") or not text:
                continue  # the "Select type..." placeholder has no value
            types.append(DocumentType(str(value), str(text).strip()))
        return types

    def find_participants(self, complaint_id, identification_ids=(), limit=8, metadata_filter=FILED_BY_FILTER):
        """Ask for the parties with each candidate ``identificationId`` until OneLegal answers with some. Returns ``(participants, identification_id_used)``; ``([], None)`` if none did."""
        candidates = list(dict.fromkeys(identification_ids))[:limit]
        for identification_id in candidates:
            participants = self.get_participants(complaint_id, identification_id, metadata_filter)
            if participants:
                return participants, identification_id
        return [], None

    def get_participants(self, complaint_id, identification_id, metadata_filter="caseParticipant-attorney"):
        """Every party OneLegal lists for the complaint, as ``Participant`` objects (with Plaintiff/Defendant).
        An answer of ``{}`` or ``[]`` means OneLegal found none for this ``identification_id``."""
        data = {"sort": "", "group": "", "filter": "", "complaintDocketId": str(complaint_id),
                "metaDataFilter": metadata_filter, "identificationId": identification_id}
        records, page = [], 1
        while True:  # OneLegal hands the list out a page at a time, with the full count in "Total"
            response = self._post(PARTICIPANTS_URL, data={**data, "page": str(page), "pageSize": "10"},
                                  headers={"X-Requested-With": "XMLHttpRequest"})
            answer = self._read_json(response, "participants")
            batch = self._records(answer)
            records += batch
            total = _pick(answer, "Total") if isinstance(answer, dict) else None
            if not batch or len(records) >= int(total or 0):
                break
            page += 1
        participants = []
        for record in records:
            if _pick(record, "IsAttorney") is True:
                continue  # the list can also hold attorneys; they are not parties
            name = _first(record, _PARTICIPANT_NAME_KEYS)
            if name is None:
                continue
            ident = _first(record, _PARTICIPANT_ID_KEYS)
            participants.append(Participant(str(ident if ident is not None else name), str(name).strip(),
                                            normalize_role(_first(record, _PARTICIPANT_ROLE_KEYS)), record))
        if records and not participants:
            raise OneLegalError("OneLegal listed parties in a format this program does not recognise (fields: "
                                + ", ".join(sorted(records[0])))
        return participants

    def search_attorneys(self, first_name="", last_name="", bar_number=""):
        """OneLegal's attorney directory search (the "Attorney Search" box on the Documents page): a list of the
        attorneys found, each a dict (Id, FirstName, MiddleName, LastName, BarNumber, FirmName, Address1, Address2, City,
        State, Zip, Email, ...). At least one search word is needed."""
        if not (first_name or last_name or bar_number):
            raise OneLegalError("Give a first name, last name or bar number to search the attorney directory.")
        response = self._post(ATTORNEY_LOOKUP_URL, data={"firstName": first_name, "lastName": last_name, "barNumber": bar_number},
                              headers={"X-Requested-With": "XMLHttpRequest"})
        answer = self._read_json(response, "attorney search")
        if not isinstance(answer, dict):
            raise OneLegalError("OneLegal answered the attorney search in an unexpected format.")
        # No matches is a normal answer (OneLegal words it in ResultsMessage: "no matches ... use ADD ATTORNEY")
        return [r for r in (answer.get("SearchResults") or []) if isinstance(r, dict)]

    def select_party(self, participant, single=False):
        """Choose a party the way OneLegal's grids do (``PartySelect`` / ``PartySelectSingle``) and return the value for
        the form's hidden field: the comma-joined ids OneLegal answers with (the party's EfmPartyId if it answers with none)."""
        party = {**participant.raw, "IsSelected": True}
        response = self._post(PARTY_SELECT_SINGLE_URL if single else PARTY_SELECT_URL,
                              data=jquery_form_data(party, "party"), headers={"X-Requested-With": "XMLHttpRequest"})
        answer = self._read_json(response, "party selection")
        if isinstance(answer, list) and answer:
            return ",".join(str(a) for a in answer)
        return str(_pick(participant.raw, "EfmPartyId") or participant.id)

    def get_document_details(self, document_type, complaint_id):
        """What OneLegal asks for once a document type is chosen: ``DocumentDetails`` with the extra fields."""
        response = self._post(DOCUMENT_DETAILS_URL, data={"documentType": document_type, "complaintId": str(complaint_id)},
                              headers={"X-Requested-With": "XMLHttpRequest"})
        data = self._read_json(response, "document details")
        if not isinstance(data, dict):
            raise OneLegalError("OneLegal answered the document details request in an unexpected format.")
        view = FilingPage(DOCUMENT_DETAILS_URL, response.status_code, str(_pick(data, "view") or ""), "DocumentDetailsView")
        return DocumentDetails(bool(_pick(data, "showDescription")), bool(_pick(data, "isDescriptionReq")), view, data)

    def upload_document(self, path, document_id, fields, storage_put=None):
        """Attach a file to the document being added, the way OneLegal's page does it:
          1. ask OneLegal for a one-file Azure upload address (``SasToken``; the file is named after the document id);
          2. PUT the file's bytes to that address;
          3. tell OneLegal the file is there (``SaveFile``) along with the document's form fields.
        ``fields`` are the form values as the page would serialise them before the upload (the file details are filled
        in by OneLegal). Raises ``OneLegalError`` with OneLegal's message if any step is refused."""
        self.store_file(path, document_id, storage_put)
        data = {"name": os.path.basename(path)}
        # "MetaData.MetaDataItems[0].StringValue" goes as model[MetaData][MetaDataItems[0]][StringValue], as the page sends it
        data.update({"model[" + "][".join(name.split(".")) + "]": value for name, value in fields.items()})
        saved = self._post(SAVE_FILE_URL, data=data, headers={"X-Requested-With": "XMLHttpRequest",
                                                              "Referer": DOCUMENTS_URL})
        if self._went_to_login(saved):
            raise OneLegalAuthError("OneLegal asked for a login. Log in to OneLegal again, then retry.")
        answer = (saved.text or "").strip()
        if saved.status_code >= 400 or answer:  # an empty answer is success; anything else is an error message
            message = " ".join(BeautifulSoup(answer, "html.parser").get_text(" ", strip=True).split()) or f"HTTP {saved.status_code}"
            raise OneLegalError(f"OneLegal did not accept the document: {message}")

    def store_file(self, path, document_id, storage_put=None):
        """Steps 1 and 2 of an upload: get a one-file Azure address named after ``document_id`` and PUT the file there."""
        if not os.path.isfile(path):
            raise OneLegalError(f"The file to upload was not found: {path}")
        extension = os.path.splitext(path)[1].lstrip(".").lower() or "part"
        upload_url = self.upload_address(f"{document_id}.{extension}")
        put = storage_put or requests.put  # not the session: OneLegal's cookies must not go to Azure
        with open(path, "rb") as f:
            stored = put(upload_url, data=f, timeout=max(REQUEST_TIMEOUT, 300),
                         headers={"x-ms-blob-type": "BlockBlob", "x-ms-date": formatdate(usegmt=True),
                                  "Content-Type": mimetypes.guess_type(path)[0] or "application/octet-stream"})
        if stored.status_code not in (200, 201):
            raise OneLegalError(f"The file could not be uploaded (HTTP {stored.status_code}).")

    def upload_address(self, filename):
        """OneLegal's one-file Azure upload address for ``filename``. Also called at login, to find out early
        whether OneLegal has changed how uploads start. Raises ``OneLegalError`` if it gives none."""
        # The address comes from OneLegal itself, so this call needs the login.
        token = self._get(SAS_TOKEN_URL, params={"filename": filename}, headers={"Referer": DOCUMENTS_URL})
        if self._went_to_login(token):
            raise OneLegalAuthError("OneLegal asked for a login. Log in to OneLegal again, then retry.")
        try:
            upload_url = token.json()
        except ValueError:
            upload_url = None
        if token.status_code != 200 or not isinstance(upload_url, str) or not upload_url.startswith("http"):
            raise OneLegalError(f"OneLegal would not give an upload address (HTTP {token.status_code}).")
        return upload_url

    def get_fees_types(self):
        """The exemption reasons on the Edit Party form's drop-down, as ``[(text, value)]``."""
        headers = {"Accept": "application/json, text/javascript, */*; q=0.01", "X-Requested-With": "XMLHttpRequest",
                   "Referer": FILER_INFO_URL}
        response = self._get(FEES_TYPES_URL, headers=headers)
        records = self._records(self._read_json(response, "exemption reasons"))
        return [(str(_pick(r, "Text") or ""), str(_pick(r, "Value") if _pick(r, "Value") is not None else ""))
                for r in records if _pick(r, "Value") not in (None, "")]

    def fees_type_needs_file(self, value):
        """Whether OneLegal wants an application attached for this exemption reason (``GetFeesTypeDetails``: ``Value`` "true")."""
        response = self._post(FEES_TYPE_DETAILS_URL, data={"feesType": value},
                              headers={"X-Requested-With": "XMLHttpRequest", "Referer": FILER_INFO_URL})
        answer = self._read_json(response, "exemption reason details")
        return isinstance(answer, dict) and str(_pick(answer, "Value")).lower() == "true"

    def request_fee_waiver(self, edit_page, path, reason_words=("fee waiver",)):
        """On a party's Edit Party form: tick "Party is requesting a new exemption from filing fees", choose the exemption
        reason (the one whose text has ``reason_words``), attach the application at ``path`` and save, the way the form's
        own script does. Returns the reason's text. Raises ``OneLegalError`` when the form or reason is not as expected."""
        form = edit_page.soup().find("form", id="formAdditionalInfoTags")
        if form is None or form.find("input", {"name": "FeesWaived"}) is None:
            raise OneLegalError("This party's Edit Party form has no 'requesting a new exemption' box.")
        reasons = self.get_fees_types()
        chosen = [r for r in reasons if all(w in r[0].lower() for w in reason_words)]
        if len(chosen) != 1:
            raise OneLegalError("Could not pick the exemption reason: OneLegal offers " + (", ".join(t for t, _ in reasons) or "none")
                                + f" (looked for one containing {' '.join(reason_words)!r}).")
        text, value = chosen[0]
        values = additional_info_values(form)
        values.update({"FeesWaived": "true", "EfspFeeWaiverFiled": "false", "EfspGovermentExempt": "false", "FeesType": value})
        self.fee_waiver_file_sent = False
        if self.fees_type_needs_file(value):
            self.fee_waiver_file_sent = True
            self.store_file(path, values.get("DocumentId", ""))
            values.update({"FileName": os.path.basename(path), "FileSaved": "false", "FileSize": ""})
            sent = {f"model[{k}]": v for k, v in values.items()}
            saved = self._post(PARTY_EDIT_FILE_URL, data=sent,
                               headers={"X-Requested-With": "XMLHttpRequest", "Referer": FILER_INFO_URL})
            answer = (saved.text or "").strip()
            if saved.status_code >= 400 or answer:
                message = " ".join(BeautifulSoup(answer, "html.parser").get_text(" ", strip=True).split()) or f"HTTP {saved.status_code}"
                raise OneLegalError(f"OneLegal did not accept the fee waiver file: {message}")
            values.update({"FileSaved": "true", "FileSize": str(os.path.getsize(path))})
        response = self._post(PARTY_EDIT_SAVE_URL, data=values, headers={"X-Requested-With": "XMLHttpRequest",
                                                                         "Referer": FILER_INFO_URL})
        if self._went_to_login(response):
            raise OneLegalAuthError("OneLegal asked for a login. Log in to OneLegal again, then retry.")
        if response.status_code >= 400:
            raise OneLegalError(f"OneLegal did not save the party (HTTP {response.status_code}).")
        return text

    def save_erroneously_sued(self, edit_page, true_name):
        """On a party's Edit Party form: tick "Party was erroneously sued", type the party's true name and save, sending
        what the form's own script sends."""
        form = edit_page.soup().find("form", id="formAdditionalInfoTags")
        if form is None or form.find("input", {"name": "ErroneouslySued"}) is None:
            raise OneLegalError("This party's Edit Party form has no 'Party was erroneously sued' box.")
        values = additional_info_values(form)
        values.update({"ErroneouslySued": "true", "ErroneouslySuedTrueName": true_name})
        values["FileSaved"] = values.get("FileSaved") or "false"
        if values.get("FeesWaived") != "true":
            values.pop("FeesType", None)  # the form's script disables the exemption reason while that box is unticked
        response = self._post(PARTY_EDIT_SAVE_URL, data=values, headers={"X-Requested-With": "XMLHttpRequest",
                                                                         "Referer": FILER_INFO_URL})
        if self._went_to_login(response):
            raise OneLegalAuthError("OneLegal asked for a login. Log in to OneLegal again, then retry.")
        if response.status_code >= 400:
            raise OneLegalError(f"OneLegal did not save the party (HTTP {response.status_code}).")

    def get_page(self, url, label=""):
        return self._page(self._get(url), label)

    def get_filer_info_page(self):
        """The "filer information" page of the order (the page the eService page's Back button goes to). OneLegal skips
        it on the way forward for some orders; asking for it directly shows what it holds (and saves a copy)."""
        return self.get_page(FILER_INFO_URL, "JtiOrderFilerInfo")

    def skip_eservice(self):
        """The eService page's SKIP E-SERVICE button: tell OneLegal no eService is wanted for this order."""
        response = self._post(ESERVICE_SKIP_URL, headers={"X-Requested-With": "XMLHttpRequest", "Referer": ESERVICE_URL})
        if self._went_to_login(response):
            raise OneLegalAuthError("OneLegal asked for a login. Log in to OneLegal again, then retry.")
        if response.status_code >= 400:
            raise OneLegalError(f"OneLegal did not skip eService (HTTP {response.status_code}).")

    def add_eservice_recipient(self, name, email):
        """Add someone to the order's eService list, as the page's "ADD NEW RECORD" does. Returns their recipient id."""
        data = {"sort": "", "group": "", "filter": "", "RecipientId": "0", "PartyToServe": name, "Email": email,
                "ParentRecipientId": "", "ParentRecipientName": "", "IsRecipientSelected": "true", "ContactId": "",
                "EfmServiceContactId": "", "NameType": "", "TypeCode": "", "TypeCodeName": "", "PartySequence": "",
                "HideDelete": "false"}
        response = self._post(ESERVICE_ADD_URL, data=data,
                              headers={"X-Requested-With": "XMLHttpRequest", "Referer": ESERVICE_URL})
        answer = self._read_json(response, "new eService recipient")
        if isinstance(answer, dict) and _pick(answer, "Errors"):
            raise OneLegalError(f"OneLegal did not add the recipient: {_pick(answer, 'Errors')}")
        added = next((r for r in self._records(answer) if _pick(r, "RecipientId")), None)
        if response.status_code >= 400 or added is None:
            raise OneLegalError(f"OneLegal did not add the recipient (HTTP {response.status_code}).")
        return str(_pick(added, "RecipientId"))

    def get_party_edit_form(self, complaint_id, party_id):
        """What OneLegal's "Edit Party" button loads on the filer information page (a form in a pop-up: fee exemption,
        interpreter, first appearance fees...), as a page"""
        response = self._post(PARTY_EDIT_URL, data={"complaintId": str(complaint_id), "partyId": str(party_id)},
                              headers={"X-Requested-With": "XMLHttpRequest", "Referer": FILER_INFO_URL})
        return self._page(response, "AdditionalInfoTagsInit")

    def submit_form(self, page, form, **overrides):
        """Submit a form from ``page`` (a ``FormData`` or a form index/id) with fields changed by keyword, and
        return the resulting page. Use ``**{"Input.Name": value}`` for names with dots."""
        if not isinstance(form, FormData):
            form = page.form(form)
        form = form.with_values(**overrides)
        headers = {"Referer": page.url}
        if form.method == "post":
            response = self._post(form.action, data=form.fields, headers=headers)
        else:
            response = self._get(form.action, params=form.fields, headers=headers)
        return self._page(response, f"submit_{form.id or 'form'}")


# ---------------------------------------------------------------------------
# Step 4: workflow
# ---------------------------------------------------------------------------

@dataclass
class FilingContext:
    """What every step can see: the client, the case number typed in, the case found, the latest page, and a
    dict ``data`` for anything a step wants to hand to a later step (or the user's choices)."""
    client: OneLegalClient
    case_number: str
    match: CaseMatch = None
    page: FilingPage = None
    data: dict = field(default_factory=dict)
    history: list = field(default_factory=list)


class WorkflowStep:
    """One page of the filing. Subclass it, set ``name`` and implement ``run(ctx)``; it should leave the page it
    ended on in ``ctx.page`` (``FilingWorkflow`` does that from the return value)."""
    name = "step"

    def run(self, ctx):  # pragma: no cover - interface
        raise NotImplementedError


class FindCaseStep(WorkflowStep):
    """Find the case among the account's matters. A case that is not there is not an error yet: the next step then tries
    OneLegal's court case search (the number is kept in ``ctx.data["not_in_matters"]``)."""
    name = "Find case"

    def run(self, ctx):
        try:
            ctx.match = ctx.client.find_case(ctx.case_number)
        except CaseNotFoundError as e:
            ctx.match = None
            ctx.data["not_in_matters"] = str(e)
        return ctx.page


class StartFilingOrderStep(WorkflowStep):
    name = "Start filing order"

    def run(self, ctx):
        if ctx.match is None and ctx.data.get("not_in_matters"):
            page = ctx.client.start_filing_by_court_search(ctx.case_number)
            if page is None:
                raise CaseNotFoundError(ctx.data["not_in_matters"] + " OneLegal's court case search did not open a filing "
                                        f"either (it answered: {ctx.client.lookup_answer}).")
            return page
        if ctx.match is None:
            raise WorkflowError("Find the case before starting the filing order.")
        return ctx.client.start_filing_order(ctx.match.matter_id, ctx.match.matter_case_id, ctx.match.case_number)


class FormStep(WorkflowStep):
    """A page whose job is to fill in and submit one of its forms. Subclass and set:

      * ``name``
      * ``form``: the form's id (str) or position (int) on the page the previous step ended on;
      * ``values(ctx)``: a dict of field names to values, built from ``ctx`` (the case, ``ctx.data``, SamWitch's own
        case info that the page put in ``ctx.data``). Anything left out keeps the value the page itself provided,
        which is how hidden fields and anti-forgery tokens get carried along;
      * ``submit``: the name of the submit button to "press" (its value is sent, as a browser would), or None;
      * ``advances``: True when OneLegal should answer with a different page. If it answers with the same page, the
        form was rejected and the step fails with OneLegal's own message (a few pages repost to themselves: False)."""
    form = 0
    submit = None
    advances = True

    def values(self, ctx):
        return {}

    def omit(self, ctx):
        """Names of the page's fields not to send (ones its scripts disable). Asked after ``values``."""
        return ()

    def run(self, ctx):
        if ctx.page is None:
            raise WorkflowError(f"'{self.name}' needs a page from the step before it.")
        form = ctx.page.form(self.form)
        values = dict(self.values(ctx))
        for name in self.omit(ctx):
            form.fields.pop(name, None)
        if self.submit and self.submit in form.submits:
            values[self.submit] = form.submits[self.submit]
        page = ctx.client.submit_form(ctx.page, form, **values)
        if self.advances and urlparse(page.url).path.lower() == urlparse(ctx.page.url).path.lower():
            reason = page.error_text() or "no reason was shown on the page"
            raise WorkflowError(f"OneLegal did not accept '{self.name}': {reason}. ")
        return page


# The Order Info page's "add an attorney" boxes
ADD_ATTORNEY_FIELDS = (
    "EfmAttorneyId", "AttorneyFirstName", "AttorneyMiddleName", "AttorneyLastName", "AttorneyBar", "AttorneyFirmName",
    "AttorneyStreetAddress", "AttorneyCity", "AttorneyState", "AttorneyPostalCode", "AttorneyEmail",
    "AttorneyPhoneNumber")


class OrderInfoStep(FormStep):
    """Page 1 of the eFile wizard ("Order Information", ``/JtiOrderInfo``): choose the attorney of record and press
    Continue. ``ctx.data["attorney"]`` is a ``FilingAttorney`` (from the dropdown; ``SELF_REPRESENTED`` files without
    an attorney, sending AttorneyId 0 as the page does) or text: a bar number or part of the name, where blank works
    when the account lists only one attorney. Everything else on the page keeps OneLegal's own defaults (the billing code is already the case
    number, and the email recipient is the logged-in contact)."""
    name = "Order info"
    form = "JtiOrderInfoForm"
    submit = "Continue"

    def values(self, ctx):
        wanted = ctx.data.get("attorney", "")
        # Not isinstance: when Streamlit reloads changed code, a choice made before the reload is of the old class
        if hasattr(wanted, "contact_id"):
            attorney = wanted
        else:
            attorney = choose_attorney(ctx.client.get_filing_attorneys(), wanted)
        ctx.data["attorney_choice"] = attorney
        if attorney.contact_id == NEW_ATTORNEY_ID:
            return self.new_attorney_values(ctx, attorney)
        if attorney.self_represented:
            return self.self_represented_values(ctx)
        values = {"AttorneyId": attorney.contact_id}
        if attorney.location_id not in (None, "", 0):  # picking an attorney in the dropdown also sets their location
            values["LocationId"] = str(attorney.location_id)
        return values

    def omit(self, ctx):
        # Choosing "Self Represented" disables the page's "add attorney" boxes, so a browser does not send them
        return ADD_ATTORNEY_FIELDS if ctx.data["attorney_choice"].self_represented else ()

    def self_represented_values(self, ctx):
        """What the page sends for "Self Represented": a firm location and an email notification. Without the location
        OneLegal rejects the order afterwards ("the attorney data was not captured").

        An attorney's own location and email come from the attorney list. Anyone else (a paralegal, a shared firm
        login) is not on that list, so they come from where the page gets them: the "Firm Location" dropdown and the
        email recipients the page loads with."""
        fields = ctx.page.form(self.form).fields
        contact_id = fields.get("EmailNotificationsList.ContactId", "")
        me = next((a for a in ctx.client.get_filing_attorneys() if a.contact_id == contact_id), None)
        location = me.location_id if me is not None else None
        if location in (None, "", 0):
            location = next(iter(ctx.client.get_firm_location_ids()), None)
        if location is None:
            raise WorkflowError("Could not find your firm location in OneLegal, which it needs even for a "
                                "self-represented filing. Nothing was submitted.")
        values = {"AttorneyId": "0", "LocationId": str(location)}
        if "NewLocation" in fields:
            values["NewLocation"] = "false"  # the page's script rewrites it in lower case
        email = str(_pick(me.raw, "EmailAddress") or "").strip() if me is not None else ""
        email = email or self.page_recipient_email(ctx.page.html)
        # A chosen status-email recipient replaces the logged-in user's address; none chosen keeps it
        email = str(ctx.data.get("notify_email") or "").strip() or email
        if email and "EmailNotificationsList.IsAttorneyInitialized" in fields:
            values.update({"EmailNotificationsList.IsAttorneyInitialized": "true",
                           "email-notifications-add-firm-contacts-multiselect": email,
                           "EmailNotificationsList.Items[0].EmailAddress": email,
                           # a checked box and its hidden twin, as the page sends them
                           "EmailNotificationsList.Items[0].SendNotifications": ["true", "false"],
                           "EmailNotificationsList.Items[0].SendInvoice": "false"})
        return values

    @staticmethod
    def page_recipient_email(html):
        """The first email notification recipient the Order Info page loads with ("" when there is none). Its script
        holds them as ``var recipientsFromModel = [{"EmailAddress": ...}];``."""
        match = re.search(r"recipientsFromModel\s*=\s*(\[.*?\])\s*;", html or "", re.S)
        try:
            recipients = json.loads(match.group(1)) if match else []
        except ValueError:
            return ""
        return next((str(r.get("EmailAddress") or "").strip() for r in recipients
                     if isinstance(r, dict) and r.get("EmailAddress")), "")

    @staticmethod
    def new_attorney_values(ctx, attorney):
        """An attorney who is not in the account's list: found in the court's directory by bar number (then name), or
        entered by hand, filling the page's "add attorney" fields the way its script does (``EfmAttorneyId`` is the
        directory id, or -1 for one entered by hand)."""
        bar = normalize_bar_number(attorney.bar_number)
        found = AddDocumentStep.find_in_directory(ctx.client, attorney, bar)
        if found is None:
            found = AddDocumentStep.manual_attorney(attorney, ctx.data.get("manual_attorney_details"))
        names = ctx.page.form("JtiOrderInfoForm").fields
        street = ", ".join(p for p in (found.get("Address1"), found.get("Address2")) if p)
        wanted = {"EfmAttorneyId": found.get("Id"), "AttorneyFirstName": found.get("FirstName"),
                  "AttorneyMiddleName": found.get("MiddleName"), "AttorneyLastName": found.get("LastName"),
                  "AttorneyBar": found.get("BarNumber"), "AttorneyFirmName": found.get("FirmName"),
                  "AttorneyStreetAddress": street, "AttorneyCity": found.get("City"), "AttorneyState": found.get("State"),
                  "AttorneyPostalCode": found.get("Zip"), "AttorneyEmail": found.get("Email")}
        if found.get("_manual"):
            wanted["AttorneyPhoneNumber"] = found.get("PhoneNumber")
        missing = [key for key in wanted if key not in names]
        if missing:
            raise WorkflowError("OneLegal's Order Info page lacks the 'add attorney' field(s) " + ", ".join(missing)
                                + ". Nothing was submitted.")
        values = {key: "" if value is None else str(value) for key, value in wanted.items()}
        values["AttorneyId"] = "-1"  # the page's own value while an attorney is being added
        location = ctx.data.get("default_location_id")
        if location not in (None, "", 0, "0"):
            values["LocationId"] = str(location)  # a new attorney has no location of their own: the firm's usual one
        return values


class EServiceOrderInfoStep(OrderInfoStep):
    """Order Info for an e-service only order: the same page, sent as OneLegal's own e-service request sends it."""
    name = "E-service order info"

    def values(self, ctx):
        return {**super().values(ctx), "GenericOrderType": "SOP", "AssignmentType": "eService"}


def jquery_form_data(value, prefix):
    """Flatten ``value`` the way jQuery's ``$.post(url, {party: value})`` encodes it (``party[Key]``, ``party[List][0][Key]``;
    null becomes empty, booleans become true/false), which is what OneLegal's page sends for a chosen party."""
    out = {}
    if isinstance(value, dict):
        for key, item in value.items():
            out.update(jquery_form_data(item, f"{prefix}[{key}]"))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            out.update(jquery_form_data(item, f"{prefix}[{index}]"))
    elif isinstance(value, bool):
        out[prefix] = "true" if value else "false"
    else:
        out[prefix] = "" if value is None else str(value)
    return out


def value_field_for_grid(view, identification_id, what):
    """The form field that holds the choice made in the grid whose ``identificationId`` is given. OneLegal names these
    fields by position (``MetaData.MetaDataItems[0].StringValue``), and the item at that position carries the same id in
    its ``...Identifier`` field, so the id is how a grid is tied to its field."""
    if identification_id:
        names = view.field_names()
        for name, value in view.all_fields().items():
            match = re.fullmatch(r"(MetaData\.MetaDataItems\[\d+\])\.Identifier", name)
            if match and str(value).lower() == str(identification_id).lower() and f"{match.group(1)}.StringValue" in names:
                return f"{match.group(1)}.StringValue"
    raise WorkflowError(f"Could not tell which of OneLegal's fields holds the {what} (no field belongs to grid "
                        f"{identification_id or '(none found)'}). Fields seen: " + ", ".join(view.field_names())
                        + ". Nothing was uploaded; send this list so the step can be set up.")


# The attorney boxes of a document form that its script leaves out when no attorney is added
BLANK_ATTORNEY_SUFFIXES = tuple(".Attorney." + name for name in (
    "FirstName", "MiddleName", "LastName", "BarNumber", "FirmName", "AddressType", "Address", "City", "State",
    "PostalCode", "Email", "PhoneType", "PhoneNumber"))


# What OneLegal asks for when "Are you Self Represented?" is ticked: (key in the contact dict, field name suffix, label,
# required). Phone is optional.
SELF_REP_CONTACT_FIELDS = (
    ("street", "Address1", "street address", True), ("city", "City", "city", True), ("state", "State", "state", True),
    ("zip", "PostalCode", "zip code", True), ("email", "Email", "email address", True), ("phone", "Phone", "phone number", False))


def self_represented_contact_values(names, contact):
    """The form fields for a self-represented filer's own contact details (``contact`` holds street, city, state, zip,
    email and optionally phone). Raises if a required one is blank or the form does not have the fields."""
    contact = {k: str(v or "").strip() for k, v in (contact or {}).items()}
    blank = [label for key, _, label, required in SELF_REP_CONTACT_FIELDS if required and not contact.get(key)]
    if blank:
        raise WorkflowError("A self-represented filer needs a " + ", ".join(blank) + ". Fill in the contact boxes first.")
    prefixes = {n[:-len("Address1")] for n in names if n.endswith(".ContactValue.Address1")}
    if len(prefixes) != 1:
        raise WorkflowError("Could not find OneLegal's self-represented contact fields on this document form. Fields seen: "
                            + ", ".join(names) + ". Nothing was uploaded.")
    prefix = next(iter(prefixes))
    missing = [suffix for _, suffix, _, _ in SELF_REP_CONTACT_FIELDS if prefix + suffix not in names]
    if missing:
        raise WorkflowError("OneLegal's self-represented contact form lacks the field(s) " + ", ".join(missing)
                            + ". Nothing was uploaded.")
    out = {prefix + suffix: contact.get(key, "") for key, suffix, _, _ in SELF_REP_CONTACT_FIELDS}
    out[prefix + "State"] = out[prefix + "State"].upper()
    return out


def split_attorney_name_parts(name):
    """``(first, middle, last)`` from "Last, First [Middle]" or "First [Middle] Last" ("" for what is missing)."""
    name = str(name or "").strip()
    if "," in name:
        last, _, rest = name.partition(",")
        parts = rest.split()
        return (parts[0] if parts else ""), " ".join(parts[1:]), last.strip()
    parts = name.split()
    if len(parts) < 2:
        return "", "", ""
    return parts[0], " ".join(parts[1:-1]), parts[-1]


def split_attorney_name(name):
    """``(first, last)`` from "Last, First [Middle]" (how OneLegal lists the firm's attorneys) or "First [Middle] Last"."""
    name = str(name or "").strip()
    if "," in name:
        last, _, rest = name.partition(",")
        parts = rest.split()
        return (parts[0] if parts else ""), last.strip()
    parts = name.split()
    return (parts[0], parts[-1]) if len(parts) >= 2 else ("", "")


def normalize_bar_number(value):
    return re.sub(r"\D", "", str(value or "")).lstrip("0")


class AddDocumentStep(WorkflowStep):
    """Documents page: add a document with the add form that is on the page. ``ctx.data`` must hold ``document_type``
    (a ``DocumentType``) and ``file_path``. When the form asks who is filing (filing party and "as to" grids), it also
    needs ``filing_party`` and ``as_to`` (``Participant`` objects) and may hold ``filer_attorney`` (a ``FilingAttorney``;
    self-represented or missing means none) and ``self_rep_contact``. A form without those grids (as an additional
    document's may be) is sent without them. Returns the Documents page as it looks afterwards."""
    name = "Add document"
    require_party_fields = False  # the lead document always needs them; others only if their form has the grids

    def run(self, ctx):
        data = ctx.data
        wanted = [("document_type", "document type"), ("file_path", "file")]
        party_keys = [("filing_party", "filing party"), ("as_to", "'as to' party")]
        missing = [label for key, label in wanted + (party_keys if self.require_party_fields else []) if not data.get(key)]
        if missing:
            raise WorkflowError("Choose the " + ", ".join(missing) + " first.")
        if ctx.page is None:
            raise WorkflowError("Complete Order Info first: there is no Documents page yet.")
        if not any(f.id == "formDocument" for f in ctx.page.forms()):
            raise WorkflowError("OneLegal's Documents page has no add-document form right now.")
        form = ctx.page.form("formDocument")
        complaint_id = form.fields.get("ComplaintId", "")
        details = ctx.client.get_document_details(data["document_type"].value, complaint_id)
        view = details.view
        names = view.field_names()
        requests_found = find_party_requests(view.html)
        has_parties = self.require_party_fields or FILED_BY_FILTER in requests_found
        # An additional document's form may ask only "Filed By", with no "As To" list
        as_to_grid, as_to_filter = requests_found.get(PLAINTIFF_FILTER), PLAINTIFF_FILTER
        if not as_to_grid:  # a Proof of Service lists every party, under "As To" or (POS030) "Party Served"
            as_to_grid = find_grid_labelled(view.html, "As To") or find_grid_labelled(view.html, "Party Served")
            as_to_filter = FILED_BY_FILTER
        has_as_to = self.require_party_fields or bool(as_to_grid)
        if has_parties:
            missing = [label for key, label in party_keys if (key != "as_to" or has_as_to) and not data.get(key)]
            if missing:
                raise WorkflowError("This document asks who is filing. Choose the " + ", ".join(missing) + " first.")
        party_field = as_to_field = None
        if has_parties:
            party_field = value_field_for_grid(view, requests_found.get(FILED_BY_FILTER), "filing party")
            if has_as_to:
                as_to_field = value_field_for_grid(view, as_to_grid, "'as to' party")
        attorney = data.get("filer_attorney") if has_parties else None
        attorney_field = None
        attorney_party = None
        new_attorney = None
        if attorney is not None and not attorney.self_represented:
            attorney_id = requests_found.get(ATTORNEY_FILTER)
            bar = normalize_bar_number(attorney.bar_number)
            on_case = ctx.client.get_participants(complaint_id, attorney_id, ATTORNEY_FILTER) if attorney_id else []
            attorney_party = next((p for p in on_case if bar and normalize_bar_number(_pick(p.raw, "BarNumber")) == bar), None)
            if attorney_party is not None:
                attorney_field = value_field_for_grid(view, attorney_id, "filing attorney")
            else:
                new_attorney = self.find_in_directory(ctx.client, attorney, bar)
        self_represented_field = find_self_represented_field(view.html)
        if attorney is not None and not attorney.self_represented and attorney_party is None and new_attorney is None:
            new_attorney = self.manual_attorney(attorney, data.get("manual_attorney_details"))
        new_attorney_values = self.new_attorney_values(names, new_attorney) if new_attorney else {}

        description = str(data.get("description", "")).strip()
        if (data["document_type"].needs_description or details.description_required) and not description:
            raise WorkflowError(f"'{data['document_type'].text}' needs a description. Type it in the Description box.")
        values = {**form.fields, **view.all_fields(), "DocumentType": data["document_type"].value, "IsTypeModified": "true",
                  "Description": description}
        if has_parties:
            filed_by_grid = requests_found.get(FILED_BY_FILTER)
            radios = single_choice_field(view.html, filed_by_grid)
            filers = data.get("filing_parties") or [data["filing_party"]]
            values[party_field] = self.select_parties(ctx, complaint_id, filed_by_grid, FILED_BY_FILTER,
                                                      filers[:1] if radios else filers, single=bool(radios))
            if radios:
                values[radios] = "on"
            else:
                values["IsSelected"] = "false"  # the grid's check box column, as the page sends it
            if as_to_field:
                values[as_to_field] = self.select_parties(ctx, complaint_id, as_to_grid, as_to_filter,
                                                          data.get("as_to_parties") or [data["as_to"]])
        if attorney_field:
            values[attorney_field] = ctx.client.select_party(attorney_party, single=True)
        values.update(new_attorney_values)
        # Some documents' forms ask only "Filed By": no self-represented box or contact fields, so none are sent
        asks_contact = bool(self_represented_field) or any(".ContactValue." in n for n in names)
        if attorney is not None and attorney.self_represented and asks_contact:
            values.update(self_represented_contact_values(names, data.get("self_rep_contact")))
        if has_parties and self_represented_field:
            values[self_represented_field] = "true" if attorney is not None and attorney.self_represented else "false"
        if attorney is not None and attorney.self_represented:
            values = {name: value for name, value in values.items() if not name.endswith(BLANK_ATTORNEY_SUFFIXES)}
        for name in ("IsEword", "DocxRequired"):  # the page's script rewrites these in lower case
            if name in values:
                values[name] = str(values[name]).lower()
        ctx.client.upload_document(data["file_path"], form.fields.get("DocumentId", ""), values)
        return ctx.client.get_page(DOCUMENTS_URL, "JtiOrderDocuments")


    def select_parties(self, ctx, complaint_id, grid_id, metadata_filter, chosen, single=False):
        """Select every party in ``chosen`` in one grid; the form field's value is all their ids, comma-joined."""
        ids = []
        for party in chosen:
            answer = ctx.client.select_party(self.current_party(ctx, complaint_id, grid_id, metadata_filter, party),
                                             single=single)
            ids.extend(i for i in answer.split(",") if i not in ids)  # OneLegal may answer with the earlier picks too
        return ",".join(ids)

    @staticmethod
    def current_party(ctx, complaint_id, grid_id, metadata_filter, chosen):
        """The party the user chose, as listed by the grid of the document details just requested. Each request for
        document details makes OneLegal issue new grid ids and it only accepts a selection made with the current one
        (a stale one is answered with an empty list), so the lists on screen cannot be reused: ask for the grid's list
        again and take the same party (by EfmPartyId, then PartyId, then name). Without a match the chosen party is
        sent with the current grid id swapped in."""
        if not grid_id:
            return chosen
        wanted = [str(_pick(chosen.raw, key) or "").lower() for key in ("EfmPartyId", "PartyId")]
        for candidate in ctx.client.get_participants(complaint_id, grid_id, metadata_filter):
            have = [str(_pick(candidate.raw, key) or "").lower() for key in ("EfmPartyId", "PartyId")]
            if any(w and w == h for w, h in zip(wanted, have)) or candidate.name.lower() == chosen.name.lower():
                return candidate
        return Participant(chosen.id, chosen.name, chosen.role, {**chosen.raw, "IdentificationId": grid_id})

    @staticmethod
    def find_in_directory(client, attorney, bar):
        """The court's directory entry for an attorney who is not yet on the case: searched by bar number, and, when that
        finds no one (or there is no bar number), by first and last name."""
        results = []
        if bar:
            results = [r for r in client.search_attorneys(bar_number=attorney.bar_number)
                       if normalize_bar_number(r.get("BarNumber")) == bar]
        how = "that bar number"
        if not results:
            first, last = split_attorney_name(attorney.name)
            if first and last:
                how = "that name"
                results = [r for r in client.search_attorneys(first_name=first, last_name=last)
                           if (str(r.get("FirstName") or "").strip().lower(), str(r.get("LastName") or "").strip().lower())
                           == (first.lower(), last.lower()) and (not bar or normalize_bar_number(r.get("BarNumber")) in ("", bar))]
        if len(results) > 1:
            raise WorkflowError(f"{attorney.label()} is not on this case, and the attorney directory lists several with "
                                f"{how}. Nothing was uploaded.")
        return results[0] if results else None  # None: not in the directory, so the attorney is entered by hand

    @staticmethod
    def manual_attorney(attorney, details):
        """A directory-style record for an attorney who is in neither the case nor the court's directory, built from what
        OneLegal's attorney list holds (name, bar number, email) and the office details typed on the page. This is what
        OneLegal's own "ADD ATTORNEY" button collects (its page marks the attorney with id -1)."""
        details = {k: str(v or "").strip() for k, v in (details or {}).items()}
        blank = [label for key, label in (("street", "street address"), ("city", "city"), ("state", "state"),
                                          ("zip", "zip code")) if not details.get(key)]
        email = str((_pick(attorney.raw, "EmailAddress") or _pick(attorney.raw, "Email")) or "").strip()
        if not email:
            blank.append("email (OneLegal's list has none for this attorney)")
        if blank:
            raise WorkflowError(f"{attorney.label()} is not on this case or in the court's attorney directory, so OneLegal "
                                "needs the attorney added by hand, which needs: " + ", ".join(blank)
                                + ". Fill in the office details box (or add them in OneLegal) and try again. Nothing was uploaded.")
        first, middle, last = split_attorney_name_parts(attorney.name)
        if not (first and last):
            raise WorkflowError(f"Could not tell the first and last name in '{attorney.name}'. Nothing was uploaded.")
        return {"Id": "-1", "FirstName": first, "MiddleName": middle, "LastName": last, "BarNumber": attorney.bar_number,
                "FirmName": details.get("firm", ""), "Address1": details["street"], "City": details["city"],
                "State": details["state"].upper(), "Zip": details["zip"], "Email": email,
                "PhoneNumber": details.get("phone", ""), "_manual": True}

    @staticmethod
    def new_attorney_values(names, found):
        """The "add attorney" fields filled the way OneLegal's page fills them when a search result is chosen."""
        prefixes = {n[:-len("Attorney.AttorneyId")] for n in names if n.endswith(".Attorney.AttorneyId")}
        if len(prefixes) != 1:
            raise WorkflowError("Could not find OneLegal's 'add attorney' fields on this document form. Fields seen: "
                                + ", ".join(names) + ". Nothing was uploaded.")
        prefix = next(iter(prefixes)) + "Attorney."
        street = ", ".join(p for p in (found.get("Address1"), found.get("Address2")) if p)
        wanted = {"AttorneyId": found.get("Id"), "FirstName": found.get("FirstName"), "MiddleName": found.get("MiddleName"),
                  "LastName": found.get("LastName"), "BarNumber": found.get("BarNumber"), "FirmName": found.get("FirmName"),
                  "Address": street, "City": found.get("City"), "State": found.get("State"), "PostalCode": found.get("Zip"),
                  "Email": found.get("Email")}
        if found.get("_manual"):  # entered by hand: the page's own search-result path does not send a phone number
            wanted["PhoneNumber"] = found.get("PhoneNumber")
        missing = [key for key in wanted if prefix + key not in names]
        if missing:
            raise WorkflowError("OneLegal's 'add attorney' form lacks the field(s) " + ", ".join(missing)
                                + ". Nothing was uploaded.")
        return {prefix + key: "" if value is None else str(value) for key, value in wanted.items()}


class AddLeadDocumentStep(AddDocumentStep):
    """The first document of the filing: always asks who is filing."""
    name = "Add lead document"
    require_party_fields = True


class ContinueFromDocumentsStep(FormStep):
    """Documents page: press CONTINUE (the page's ``continue-form``, which has no fields of its own) to go on to the
    next page of the order. OneLegal only lets this through once the order has a document. The page it lands on is left
    in ``ctx.page``"""
    name = "Continue from documents"
    form = "continue-form"


@dataclass
class FilerParty:
    """A party in the filer information page's table."""
    party_id: str
    complaint_id: str
    name: str
    role: str
    fee_exemption: str  # OneLegal's text for the party's fee exemption ("" when none)
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def has_fee_exemption(self):
        """True when OneLegal already records a fee exemption (a type, a waiver filed, or government exempt)."""
        return bool(self.fee_exemption or _pick(self.raw, "FeesWaived") or _pick(self.raw, "EfspFeeWaiverFiled")
                    or _pick(self.raw, "EfspGovermentExempt"))


def additional_info_values(form):
    """The values the Edit Party form's script sends on save, from the form's HTML (a ``<form>`` tag): every named
    input with a check box as "true"/"false" by whether it is ticked, leaving out the inputs the script disables
    (the true-name box unless "erroneously sued" is ticked)."""
    values = {}
    for tag in form.find_all("input"):
        name = tag.get("name")
        if not name or tag.get("type") in ("button", "submit"):
            continue
        if tag.get("type") == "checkbox":
            values[name] = "true" if tag.has_attr("checked") else "false"
        elif tag.get("type") != "hidden" or name not in values:
            values[name] = tag.get("value") or ""
    if values.get("ErroneouslySued") != "true":
        values.pop("ErroneouslySuedTrueName", None)
    values.pop("FileName", None)  # only present once a file is attached
    return values


def filer_info_parties(page):
    """The parties listed on the filer information page (their data is written into the page for its table)."""
    match = re.search(r'"data":\{"Data":(\[.*?\]),"Total":\d+\}', page.html or "", re.S)
    if not match:
        return []
    try:
        records = json.loads(match.group(1))
    except ValueError:
        return []
    return [FilerParty(str(_pick(r, "PartyId") or ""), str(_pick(r, "ComplaintId") or ""),
                       str(_pick(r, "FullName") or _pick(r, "PartyDisplayName") or ""), str(_pick(r, "Role") or ""),
                       str(_pick(r, "FeesTypeText") or ""), r)
            for r in records if isinstance(r, dict) and _pick(r, "PartyId") and _pick(r, "ComplaintId")]  # other grids (eService recipients) have neither


def filing_party_row(parties, filing_party):
    """The filer information table's row for the party the documents are filed by (``filing_party`` is the
    ``Participant`` chosen on the Documents page): matched by EfmPartyId, then by name. None when it is not listed."""
    if filing_party is None:
        return None
    efm = str(_pick(filing_party.raw, "EfmPartyId") or "")
    for party in parties:
        if efm and str(_pick(party.raw, "EfmPartyId") or "") == efm:
            return party
    name = " ".join(str(filing_party.name).lower().split())
    return next((p for p in parties if " ".join(p.name.lower().split()) == name), None)


class ErroneouslySuedStep(WorkflowStep):
    """Filer information page: mark each party in ``ctx.data["erroneously_sued"]`` (``[(Participant, true name)]``) as
    erroneously sued, then load the page again and check OneLegal saved it. Must run before ``FeeWaiverStep``: this save
    can clear a party's fee exemption. Parties that lost one are listed in ``ctx.data["fee_exemption_lost"]``."""
    name = "Erroneously sued"

    def run(self, ctx):
        page = ctx.page
        if page is None or not filer_info_parties(page):
            page = ctx.client.get_filer_info_page()
        ctx.data["fee_exemption_lost"] = []
        for filing_party, true_name in ctx.data["erroneously_sued"]:
            party = filing_party_row(filer_info_parties(page), filing_party)
            if party is None:
                raise WorkflowError(f"{filing_party.name} is not in OneLegal's filer information table, so they could not "
                                    "be marked as erroneously sued.")
            edit_page = ctx.client.get_party_edit_form(party.complaint_id, party.party_id)
            ctx.client.save_erroneously_sued(edit_page, true_name)
            page = ctx.client.get_filer_info_page()
            saved = filing_party_row(filer_info_parties(page), filing_party)
            if (saved is None or not _pick(saved.raw, "ErroneouslySued")
                    or str(_pick(saved.raw, "ErroneouslySuedTrueName") or "").strip() != true_name):
                raise WorkflowError(f"OneLegal did not save {filing_party.name} as erroneously sued. Check the party in "
                                    "OneLegal (Edit Party).")
            if party.has_fee_exemption and not saved.has_fee_exemption:
                ctx.data["fee_exemption_lost"].append(filing_party.name)
        return page


class FeeWaiverStep(WorkflowStep):
    """Filer information page: for the filing party only (``ctx.data["filing_party"]``), when OneLegal shows no fee
    exemption on record, open Edit Party, ask for a new exemption (reason: fee waiver), attach the application
    (``ctx.data["fee_waiver_file"]``) and save. Then, as the website does after SAVE, the page is loaded again and checked:
    the party must show the exemption and, when a file was sent, the file's name (``ctx.data["fee_waiver_listed_file"]``).
    ``ctx.data["fee_waiver_applied"]`` lists the parties done (empty when the filing party already has an exemption)."""
    name = "Fee waiver"

    def run(self, ctx):
        path = ctx.data.get("fee_waiver_file")
        if not path:
            raise WorkflowError("Choose the fee waiver file first.")
        page = ctx.page
        if page is None or not filer_info_parties(page):
            page = ctx.client.get_filer_info_page()
        parties = filer_info_parties(page)
        if not parties:
            raise WorkflowError("OneLegal is not showing a filer information page (it skips it when no party's fees apply).")
        ctx.data["fee_waiver_applied"] = []
        if ctx.data.get("filing_party") is None:
            raise WorkflowError("Choose the filing party first: the fee waiver is requested for that party only.")
        party = filing_party_row(parties, ctx.data["filing_party"])
        if party is None:
            raise WorkflowError(f"The filing party {ctx.data['filing_party'].name} is not in the filer information table.")
        if party.has_fee_exemption:
            return page
        edit_page = ctx.client.get_party_edit_form(party.complaint_id, party.party_id)
        ctx.client.request_fee_waiver(edit_page, path)
        name = party.name or ctx.data["filing_party"].name
        page = ctx.client.get_filer_info_page()
        saved = filing_party_row(filer_info_parties(page), ctx.data["filing_party"])
        if saved is None:
            raise WorkflowError(f"The fee waiver for {name} was sent, but it could not be checked: the reloaded filer "
                                "information page does not list the party. Check it in OneLegal.")
        if not saved.has_fee_exemption:
            raise WorkflowError(f"OneLegal did not save the fee waiver: after reloading, {name} still shows no fee exemption.")
        listed = str(_pick(saved.raw, "FileName") or "")
        if ctx.client.fee_waiver_file_sent and not listed:
            raise WorkflowError(f"OneLegal saved the fee waiver for {name} but lists NO attached file. Attach it in "
                                "OneLegal (Edit Party) before submitting.")
        ctx.data["fee_waiver_listed_file"] = listed
        ctx.data["fee_waiver_applied"].append(name)
        return page


class ContinueFromFilerInfoStep(FormStep):
    """Filer information page: press CONTINUE (its only form, which posts to ``/JtiOrderFilerInfo/Continue``) to go on
    to the eService page."""
    name = "Continue from filer information"
    form = 0


@dataclass
class EServiceRecipient:
    """A line of the eService page's "eService List" (or "eCopy Recipients") table."""
    recipient_id: str
    name: str
    email: str
    selected: bool
    raw: dict = field(default_factory=dict, repr=False)

    def label(self):
        return f"{self.name}  <{self.email}>" if self.email else self.name


@dataclass
class EServiceInfo:
    """What the eService page offers: the submitting attorney's own check box, the eService list and the eCopy list."""
    submitter_name: str = ""
    submitter_email: str = ""
    has_submitter: bool = False
    submitter_selected: bool = False
    recipients: list = field(default_factory=list)
    ecopy: list = field(default_factory=list)


def _grid_records(html, grid_id):
    """The rows written into a Kendo grid's script (``jQuery("#<grid_id>").kendoGrid({... "data":{"Data":[...]}``)."""
    start = (html or "").find(f'jQuery("#{grid_id}").kendoGrid(')
    if start < 0:
        return []
    end = html.find(".kendoGrid(", start + len(f'jQuery("#{grid_id}").kendoGrid('))
    match = re.search(r'"data":\{"Data":(\[.*?\]),"Total":\d+\}', html[start:end if end > 0 else len(html)], re.S)
    if not match:
        return []
    try:
        return [r for r in json.loads(match.group(1)) if isinstance(r, dict)]
    except ValueError:
        return []


def eservice_info(page):
    """Read the eService page. A page without the eService form gives an empty ``EServiceInfo`` (``has_submitter`` False
    and no recipients)."""
    info = EServiceInfo()
    soup = page.soup()
    box = soup.find("input", {"id": "IsServiceRecipientSelected", "type": "checkbox"})
    if box is not None:
        info.has_submitter = True
        info.submitter_selected = box.has_attr("checked")
        spans = [s.get_text(" ", strip=True) for s in box.find_next_siblings("span", limit=2)]
        info.submitter_name, info.submitter_email = (spans + ["", ""])[:2]

    def rows(grid_id):
        return [EServiceRecipient(str(_pick(r, "RecipientId") or ""), str(_pick(r, "PartyToServe") or ""),
                                  str(_pick(r, "Email") or ""), bool(_pick(r, "IsRecipientSelected")), r)
                for r in _grid_records(page.html, grid_id)]
    info.recipients = rows("ServiceRecipient")
    info.ecopy = rows("ECopyRecipient")
    return info


def _recipients_json(recipients, chosen):
    """The grid's list as the page's own script sends it (``ServiceRecipientReturn``): each row with whether it is
    selected. ``chosen`` is the set of recipient ids to select (None keeps what the page shows)."""
    rows = []
    for r in recipients:
        row = {"RecipientId": _pick(r.raw, "RecipientId"), "PartyToServe": r.name, "Email": r.email}
        if "CustomerId" in r.raw:
            row["CustomerId"] = r.raw["CustomerId"]
        row["ParentRecipientId"] = _pick(r.raw, "ParentRecipientId")
        row["IsRecipientSelected"] = r.selected if chosen is None else r.recipient_id in chosen
        rows.append(row)
    return json.dumps(rows, separators=(",", ":"))


class EServiceStep(FormStep):
    """eService page: press CONTINUE with chosen recipients. ``ctx.data["eservice_recipients"]`` is the set of recipient ids
    to send eService to, ``ctx.data["eservice_include_submitter"]`` whether the submitting attorney is one of them, and
    ``ctx.data["eservice_ecopy"]`` (optional) the eCopy recipient ids (without it the page's own choices stay). The page's
    script puts both lists, as JSON, in two hidden fields before posting its form; so does this step."""
    name = "eService recipients"
    form = "formContinue"

    def run(self, ctx):
        if ctx.page is None or not any(f.id == "formContinue" for f in ctx.page.forms()):
            ctx.page = ctx.client.get_page(ESERVICE_URL, "OrderEService")
            if not any(f.id == "formContinue" for f in ctx.page.forms()):
                raise WorkflowError("OneLegal is not showing its eService page.")
        return super().run(ctx)

    def values(self, ctx):
        info = eservice_info(ctx.page)
        known = {r.recipient_id for r in info.recipients}
        chosen = {str(i) for i in ctx.data.get("eservice_recipients", ())}
        unknown = chosen - known
        if unknown:
            raise WorkflowError("These eService recipients are not on OneLegal's page any more: " + ", ".join(sorted(unknown)))
        values = {"ServiceRecipientReturn": _recipients_json(info.recipients, chosen) if info.recipients else ""}
        if info.has_submitter:
            values["IsServiceRecipientSelected"] = "true" if ctx.data.get("eservice_include_submitter") else "false"
        if info.ecopy:
            ecopy = ctx.data.get("eservice_ecopy")
            values["ECopyRecipientReturn"] = _recipients_json(info.ecopy, None if ecopy is None else {str(i) for i in ecopy})
        return values


class SkipEServiceStep(WorkflowStep):
    """eService page: SKIP E-SERVICE (``POST /OrderEService/Skip``, then on to the Review page, as the page's script does)."""
    name = "Skip eService"

    def run(self, ctx):
        ctx.client.skip_eservice()
        return ctx.client.get_page(REVIEW_URL, "JtiOrderReview")


def review_summary(page):
    """What the Review page says is about to be filed, as one line of text (its pop-ups and scripts left out)."""
    soup = BeautifulSoup(page.html or "", "html.parser")
    form = soup.find("form", id="JtiOrderReviewForm")
    if form is None:
        return ""
    for tag in form.find_all(["script", "style", "button"]) + form.find_all(id=["noPaymentSubmitModal", "newCard"]):
        tag.extract()
    return " ".join(form.get_text(" ", strip=True).split())


def review_total(html):
    """The "ESTIMATED ORDER TOTAL" on a Review page as a number, or None when it shows none."""
    text = BeautifulSoup(html or "", "html.parser").get_text(" ", strip=True)
    match = re.search(r"ESTIMATED\s+ORDER\s+TOTAL\s*(-?)\s*\$\s*([\d,]+(?:\.\d+)?)", text, re.I)
    if not match:
        return None
    return float(match.group(1) + match.group(2).replace(",", ""))


def review_problem(page):
    """Why this Review page cannot be submitted from here ("" when it can)."""
    soup = BeautifulSoup(page.html or "", "html.parser")
    form = soup.find("form", id="JtiOrderReviewForm")
    if form is None:
        return "OneLegal is not showing the Review page. Finish the earlier pages first."
    card = form.find(attrs={"name": "ccNSInternalID"})
    if card is not None and not card.get("value"):
        return "OneLegal wants a payment card chosen on the Review page. Submit this order on the OneLegal website."
    if any(not box.has_attr("checked") for box in form.find_all("input", type="checkbox")):
        return ("The Review page has an agreement or option box that this program does not fill in. Submit this order on "
                "the OneLegal website.")
    return ""


class SubmitOrderStep(WorkflowStep):
    """Review page: press SUBMIT, which files the order with the court (and charges any fees). Only ever run after the
    user has confirmed it. It is sent at most once per order: ``ctx.data["submit_sent"]`` is set before the request, so a
    lost connection cannot lead to a second filing. ``ctx.data["submit_accepted"]`` is False when OneLegal answers with
    the Review page again (not filed)."""
    name = "Submit order"

    def run(self, ctx):
        if ctx.data.get("submit_sent"):
            raise WorkflowError("SUBMIT was already sent for this order. Check Orders in OneLegal before doing anything else.")
        page = ctx.page
        problem = review_problem(page) if page is not None else "There is no Review page yet."
        if problem:
            raise WorkflowError(problem)
        fields = {**page.form("JtiOrderReviewForm").fields, "SubmitButton": "SUBMIT"}
        ctx.data["submit_sent"] = True
        try:
            response = ctx.client._post(REVIEW_SUBMIT_URL, data=fields, headers={"Referer": REVIEW_URL})
            result = ctx.client._page(response, "JtiOrderReview_Submit")
        except Exception as e:
            raise WorkflowError(f"SUBMIT was sent but no clear answer came back ({e}). The order MAY have been filed: "
                                "check Orders in OneLegal before trying again.") from e
        if result.status >= 400:
            raise WorkflowError(f"OneLegal answered SUBMIT with an error (HTTP {result.status}). Check Orders in OneLegal "
                                "before trying again.")
        ctx.data["submit_accepted"] = not any(f.id == "JtiOrderReviewForm" for f in result.forms())
        if not ctx.data["submit_accepted"]:
            ctx.data["submit_sent"] = False  # OneLegal showed the Review page again: nothing was filed
        return result


class FilingWorkflow:
    """Runs steps in order. Stops at the first error and says which step failed; ``stop_after`` (a step name) runs
    up to and including that step, which is how a half-built workflow is tried one page at a time."""

    def __init__(self, steps=None):
        self.steps = list(steps) if steps is not None else self.default_steps()

    @staticmethod
    def default_steps():
        return [FindCaseStep(), StartFilingOrderStep()]

    def run(self, ctx, stop_after=None, on_step=None):
        for step in self.steps:
            if on_step:
                on_step(step.name)
            try:
                page = step.run(ctx)
            except OneLegalError as e:
                e.step = step.name
                raise
            except Exception as e:
                raise WorkflowError(f"'{step.name}' failed: {e}") from e
            if page is not None:
                ctx.page = page
            ctx.history.append(step.name)
            if stop_after and step.name == stop_after:
                break
        return ctx
