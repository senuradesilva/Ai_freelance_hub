import math
import os
from datetime import date, datetime

from flask import Flask, flash, redirect, render_template, request, session, url_for
from mysql.connector import Error as MySQLError
from werkzeug.security import check_password_hash, generate_password_hash

import db

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-only-change-me")
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

PAYMENT_METHODS = ("Card", "Bank Transfer", "PayPal", "Cash")

# ---------------- HELPERS ----------------

def current_user():
    uid = session.get("user_id")
    role = session.get("role")
    if role == "Client":
        return db.fetch_one("SELECT *, CONCAT(FirstName,' ',LastName) AS Name FROM Client WHERE ClientID=%s", (uid,))
    if role == "Freelancer":
        return db.fetch_one("SELECT *, CONCAT(FirstName,' ',LastName) AS Name FROM Freelancer WHERE FreelancerID=%s", (uid,))
    return None

def calc_days_text(deadline):
    if not isinstance(deadline, date):
        return "No deadline"
    if isinstance(deadline, datetime):
        deadline = deadline.date()
    delta = (deadline - date.today()).days
    if delta < 0: return "Overdue"
    if delta == 0: return "Due today"
    if delta == 1: return "1 day left"
    return f"{delta} days left"

def enrich_project(project):
    p = dict(project)
    p["days_text"] = calc_days_text(p.get("Deadline"))
    p["requirements"] = db.fetch_all("SELECT * FROM ProjectRequirement WHERE ProjectID=%s", (p["ProjectID"],))
    return p

def enrich_assignment(a):
    a = dict(a)
    # FIX: Payment table eke AssignmentID na, ProjectID thiyenne
    pay = db.fetch_one("SELECT PaymentID FROM Payment WHERE ProjectID=%s", (a.get("ProjectID"),))
    rev = db.fetch_one("SELECT ReviewID FROM Review WHERE AssignmentID=%s", (a["AssignmentID"],))
    a["has_payment"] = bool(pay)
    a["has_review"] = bool(rev)
    return a

def login_required():
    if "user_id" not in session:
        flash("Please login first.")
        return False
    return True

def parse_amount(value):
    amount = float(value)
    if not math.isfinite(amount):
        raise ValueError("amount must be finite")
    return amount

def find_project(pid):
    return db.fetch_one("SELECT p.*, CONCAT(c.FirstName,' ',c.LastName) AS ClientName FROM Project p JOIN Client c ON p.ClientID=c.ClientID WHERE p.ProjectID=%s", (pid,))

def find_assignment(aid):
    return db.fetch_one("""
        SELECT a.*, pr.ProjectID, pr.FreelancerID, pr.ProposedAmount, p.ProjectTitle, p.ClientID
        FROM Assignment a JOIN Proposal pr ON a.ProposalID=pr.ProposalID
        JOIN Project p ON pr.ProjectID=p.ProjectID WHERE a.AssignmentID=%s
    """, (aid,))

def get_all_skills():
    try:
        return db.fetch_all("SELECT * FROM AISkill ORDER BY SkillName")
    except Exception:
        return []

def get_my_skills(uid):
    return session.get("my_skills", [])

@app.errorhandler(MySQLError)
def handle_db_error(err):
    flash(f"Database error: {err.msg}")
    return redirect(url_for("index"))

# ---------------- HOME / PROJECTS ----------------

@app.route("/")
def index():
    try:
        rows = db.fetch_all("SELECT p.*, CONCAT(c.FirstName,' ',c.LastName) AS ClientName FROM Project p JOIN Client c ON p.ClientID=c.ClientID ORDER BY p.CreatedDate DESC LIMIT 3")
        featured = [enrich_project(p) for p in rows]
    except MySQLError:
        featured = []
    return render_template("index.html", sample_projects=featured)

@app.route("/projects")
def projects_page():
    q = request.args.get("q","").strip()
    if q:
        like_q = f"%{q}%"
        rows = db.fetch_all("SELECT p.*, CONCAT(c.FirstName,' ',c.LastName) AS ClientName FROM Project p JOIN Client c ON p.ClientID=c.ClientID WHERE p.ProjectTitle LIKE %s OR p.ProjectDescription LIKE %s ORDER BY p.CreatedDate DESC", (like_q, like_q))
    else:
        rows = db.fetch_all("SELECT p.*, CONCAT(c.FirstName,' ',c.LastName) AS ClientName FROM Project p JOIN Client c ON p.ClientID=c.ClientID ORDER BY p.CreatedDate DESC")
    return render_template("projects.html", projects=[enrich_project(p) for p in rows], q=q.lower())

@app.route("/project/<int:project_id>")
def project_detail(project_id):
    project = find_project(project_id)
    if not project:
        flash("Project not found.")
        return redirect(url_for("projects_page"))
    role = session.get("role"); uid = session.get("user_id")
    assignment = db.fetch_one("SELECT a.*, pr.ProjectID, pr.FreelancerID, pr.ProposedAmount FROM Assignment a JOIN Proposal pr ON a.ProposalID=pr.ProposalID WHERE pr.ProjectID=%s", (project_id,))
    is_owner = (role=="Client" and project["ClientID"]==uid)
    is_assigned = bool(assignment and role=="Freelancer" and assignment["FreelancerID"]==uid)
    proposals=[]
    if is_owner:
        proposals = db.fetch_all("SELECT pr.*, CONCAT(f.FirstName,' ',f.LastName) AS FreelancerName FROM Proposal pr JOIN Freelancer f ON pr.FreelancerID=f.FreelancerID WHERE pr.ProjectID=%s ORDER BY pr.SubmissionDate DESC", (project_id,))
    elif role=="Freelancer" and uid:
        proposals = db.fetch_all("SELECT pr.*, CONCAT(f.FirstName,' ',f.LastName) AS FreelancerName FROM Proposal pr JOIN Freelancer f ON pr.FreelancerID=f.FreelancerID WHERE pr.ProjectID=%s AND pr.FreelancerID=%s", (project_id, uid))
    payment=None; review=None
    if assignment:
        if is_owner or is_assigned:
            # FIX: Payment hoyanne ProjectID walin
            payment = db.fetch_one("SELECT * FROM Payment WHERE ProjectID=%s", (assignment["ProjectID"],))
        review = db.fetch_one("SELECT * FROM Review WHERE AssignmentID=%s", (assignment["AssignmentID"],))
    return render_template("project_detail.html", project=enrich_project(project), proposals=proposals, assignment=assignment, payment=payment, review=review, role=role, user_id=uid, is_owner=is_owner, is_assigned_freelancer=is_assigned)

# ---------------- APPLY / SELECT / COMPLETE ----------------

@app.route("/apply/<int:project_id>", methods=["POST"])
def apply(project_id):
    if not login_required(): return redirect(url_for("login"))
    if session.get("role")!="Freelancer":
        flash("Only freelancers can apply."); return redirect(url_for("project_detail", project_id=project_id))
    project = find_project(project_id)
    if not project or project["ProjectStatus"]!="Open":
        flash("Project is not available."); return redirect(url_for("projects_page"))
    existing = db.fetch_one("SELECT ProposalID FROM Proposal WHERE ProjectID=%s AND FreelancerID=%s", (project_id, session["user_id"]))
    if existing:
        flash("You already applied."); return redirect(url_for("project_detail", project_id=project_id))
    message = request.form.get("message","").strip()
    price = request.form.get("price","").strip()
    try:
        amount = parse_amount(price)
        if not message or amount<=0: raise ValueError
    except ValueError:
        flash("Enter a valid message and amount."); return redirect(url_for("project_detail", project_id=project_id))
    db.execute_query("INSERT INTO Proposal (FreelancerID, ProjectID, ProposedAmount, ProposalDescription, SubmissionDate, ProposalStatus) VALUES (%s,%s,%s,%s,%s,'Pending')", (session["user_id"], project_id, amount, message, date.today()))
    flash("Proposal submitted successfully!"); return redirect(url_for("dashboard"))

@app.route("/select-proposal/<int:proposal_id>", methods=["POST"])
def select_proposal(proposal_id):
    if not login_required(): return redirect(url_for("login"))
    if session.get("role")!="Client":
        flash("Only clients can select freelancers."); return redirect(url_for("dashboard"))
    prop = db.fetch_one("SELECT * FROM Proposal WHERE ProposalID=%s", (proposal_id,))
    if not prop:
        flash("Proposal not found."); return redirect(url_for("dashboard"))
    project = find_project(prop["ProjectID"])
    if not project or project["ClientID"]!=session["user_id"]:
        flash("Unauthorized action."); return redirect(url_for("dashboard"))
    if project["ProjectStatus"]!="Open":
        flash("Project already assigned."); return redirect(url_for("dashboard"))
    db.execute_query("UPDATE Proposal SET ProposalStatus='Accepted' WHERE ProposalID=%s", (proposal_id,))
    db.execute_query("UPDATE Proposal SET ProposalStatus='Rejected' WHERE ProjectID=%s AND ProposalID!=%s", (project["ProjectID"], proposal_id))
    db.execute_query("UPDATE Project SET ProjectStatus='Assigned' WHERE ProjectID=%s", (project["ProjectID"],))
    today = date.today()
    db.execute_query("INSERT INTO Assignment (ProposalID, AssignmentDate, StartDate, DueDate, AssignmentStatus) VALUES (%s,%s,%s,%s,'In Progress')", (proposal_id, today, today, project["Deadline"]))
    flash("Freelancer assigned successfully!"); return redirect(url_for("project_detail", project_id=project["ProjectID"]))

@app.route("/complete-assignment/<int:assignment_id>", methods=["POST"])
def complete_assignment(assignment_id):
    if not login_required(): return redirect(url_for("login"))
    assignment = find_assignment(assignment_id)
    if not assignment:
        flash("Assignment not found."); return redirect(url_for("dashboard"))
    role=session.get("role"); uid=session.get("user_id")
    allowed = (role=="Client" and assignment["ClientID"]==uid) or (role=="Freelancer" and assignment["FreelancerID"]==uid)
    if not allowed:
        flash("Unauthorized action."); return redirect(url_for("dashboard"))
    if assignment["AssignmentStatus"]!="In Progress":
        flash("Assignment already completed."); return redirect(url_for("dashboard"))
    db.execute_query("UPDATE Assignment SET AssignmentStatus='Completed' WHERE AssignmentID=%s", (assignment_id,))
    db.execute_query("UPDATE Project SET ProjectStatus='Completed' WHERE ProjectID=%s", (assignment["ProjectID"],))
    flash("Assignment completed!"); return redirect(url_for("project_detail", project_id=assignment["ProjectID"]))

# ---------------- PAYMENT / REVIEW ----------------

@app.route("/pay-assignment/<int:assignment_id>", methods=["POST"])
def pay_assignment(assignment_id):
    if not login_required(): return redirect(url_for("login"))
    if session.get("role")!="Client":
        flash("Only clients can make payments."); return redirect(url_for("dashboard"))
    assignment = find_assignment(assignment_id)
    if not assignment:
        flash("Assignment not found."); return redirect(url_for("dashboard"))
    if assignment["ClientID"]!=session["user_id"]:
        flash("Unauthorized payment."); return redirect(url_for("dashboard"))
    if assignment["AssignmentStatus"]!="Completed":
        flash("Complete the assignment first."); return redirect(url_for("dashboard"))
    if db.fetch_one("SELECT PaymentID FROM Payment WHERE ProjectID=%s", (assignment["ProjectID"],)):
        flash("Payment already recorded."); return redirect(url_for("dashboard"))
    method = request.form.get("payment_method","Card")
    if method not in PAYMENT_METHODS: method="Card"
    # FIX: Payment columns = ProjectID, ClientID, Amount, PaymentDate, PaymentMethod, PaymentStatus
    db.execute_query("INSERT INTO Payment (ProjectID, ClientID, Amount, PaymentDate, PaymentMethod, PaymentStatus) VALUES (%s,%s,%s,%s,%s,'Paid')", (assignment["ProjectID"], session["user_id"], assignment["ProposedAmount"], date.today(), method))
    flash("Payment recorded successfully!"); return redirect(url_for("project_detail", project_id=assignment["ProjectID"]))

@app.route("/review-assignment/<int:assignment_id>", methods=["POST"])
def review_assignment(assignment_id):
    if not login_required(): return redirect(url_for("login"))
    if session.get("role")!="Client":
        flash("Only clients can leave reviews."); return redirect(url_for("dashboard"))
    assignment = find_assignment(assignment_id)
    if not assignment:
        flash("Assignment not found."); return redirect(url_for("dashboard"))
    if assignment["ClientID"]!=session["user_id"]:
        flash("Unauthorized action."); return redirect(url_for("dashboard"))
    if not db.fetch_one("SELECT PaymentID FROM Payment WHERE ProjectID=%s", (assignment["ProjectID"],)):
        flash("Please complete payment first."); return redirect(url_for("dashboard"))
    if db.fetch_one("SELECT ReviewID FROM Review WHERE AssignmentID=%s", (assignment_id,)):
        flash("Review already submitted."); return redirect(url_for("dashboard"))
    try:
        rating = int(request.form.get("rating","5"))
        if rating<1 or rating>5: raise ValueError
    except ValueError:
        flash("Rating must be between 1 and 5."); return redirect(url_for("dashboard"))
    comment = request.form.get("review_comment","").strip()
    if not comment:
        flash("Please write a review."); return redirect(url_for("dashboard"))
    # FIX: Review ekata ProjectID one
    db.execute_query("INSERT INTO Review (AssignmentID, ClientID, FreelancerID, ProjectID, Rating, ReviewComment, ReviewDate) VALUES (%s,%s,%s,%s,%s,%s,%s)", (assignment_id, session["user_id"], assignment["FreelancerID"], assignment["ProjectID"], rating, comment, date.today()))
    flash("Review submitted!"); return redirect(url_for("project_detail", project_id=assignment["ProjectID"]))

# ---------------- POST PROJECT ----------------

@app.route("/post-project", methods=["GET","POST"])
def post_project():
    if not login_required(): return redirect(url_for("login"))
    if session.get("role")!="Client":
        flash("Only clients can post projects."); return redirect(url_for("dashboard"))
    if request.method=="POST":
        title=request.form.get("title","").strip(); description=request.form.get("description","").strip()
        try:
            minimum=parse_amount(request.form.get("min_budget","0")); maximum=parse_amount(request.form.get("max_budget","0"))
            deadline=datetime.strptime(request.form.get("deadline",""), "%Y-%m-%d").date()
            if not title or not description or minimum<=0 or maximum<minimum or deadline<date.today(): raise ValueError
        except ValueError:
            flash("Please enter valid project details and deadline."); return render_template("post_project.html")
        pid=db.execute_query("INSERT INTO Project (ClientID, ProjectTitle, ProjectDescription, MinimumBudget, MaximumBudget, CreatedDate, Deadline, ProjectStatus) VALUES (%s,%s,%s,%s,%s,%s,%s,'Open')", (session["user_id"], title, description, minimum, maximum, datetime.now(), deadline))
        req_title=request.form.get("req_title","").strip(); req_desc=request.form.get("req_desc","").strip()
        if req_title:
            db.execute_query("INSERT INTO ProjectRequirement (ProjectID, RequirementTitle, RequirementDescription, Priority, IsMandatory) VALUES (%s,%s,%s,'High',%s)", (pid, req_title, req_desc or req_title, True))
        flash("Project posted successfully!"); return redirect(url_for("projects_page"))
    return render_template("post_project.html")

# ---------------- DASHBOARD ----------------

@app.route("/dashboard")
def dashboard():
    if not login_required(): return redirect(url_for("login"))
    role=session.get("role"); uid=session.get("user_id")
    my_projects=[]; received_proposals=[]; my_proposals=[]; my_assignments=[]
    if role=="Client":
        my_projects=[enrich_project(p) for p in db.fetch_all("SELECT * FROM Project WHERE ClientID=%s ORDER BY CreatedDate DESC", (uid,))]
        received_proposals=db.fetch_all("SELECT pr.*, p.ProjectTitle, CONCAT(f.FirstName,' ',f.LastName) AS FreelancerName FROM Proposal pr JOIN Project p ON pr.ProjectID=p.ProjectID JOIN Freelancer f ON pr.FreelancerID=f.FreelancerID WHERE p.ClientID=%s ORDER BY pr.SubmissionDate DESC", (uid,))
        my_assignments=[enrich_assignment(a) for a in db.fetch_all("SELECT a.*, pr.ProjectID, pr.FreelancerID, p.ProjectTitle FROM Assignment a JOIN Proposal pr ON a.ProposalID=pr.ProposalID JOIN Project p ON pr.ProjectID=p.ProjectID WHERE p.ClientID=%s ORDER BY a.AssignmentDate DESC", (uid,))]
    else:
        my_assignments=[enrich_assignment(a) for a in db.fetch_all("SELECT a.*, pr.ProjectID, pr.FreelancerID, p.ProjectTitle FROM Assignment a JOIN Proposal pr ON a.ProposalID=pr.ProposalID JOIN Project p ON pr.ProjectID=p.ProjectID WHERE pr.FreelancerID=%s ORDER BY a.AssignmentDate DESC", (uid,))]
        my_proposals=db.fetch_all("SELECT pr.*, p.ProjectTitle FROM Proposal pr JOIN Project p ON pr.ProjectID=p.ProjectID WHERE pr.FreelancerID=%s ORDER BY pr.SubmissionDate DESC", (uid,))
    return render_template("dashboard.html", user=session.get("user"), role=role, my_projects=my_projects, received_proposals=received_proposals, my_proposals=my_proposals, my_assignments=my_assignments)

# ---------------- PROFILE ----------------

@app.route("/profile", methods=["GET","POST"])
def profile():
    if not login_required(): return redirect(url_for("login"))
    user_obj=current_user(); role=session.get("role"); uid=session.get("user_id")
    if not user_obj:
        flash("User not found."); return redirect(url_for("logout"))
    all_skills = get_all_skills()
    my_skills = get_my_skills(uid) if role=="Freelancer" else []
    if request.method=="POST":
        if role=="Freelancer":
            description=request.form.get("description","").strip()
            hourly_rate=user_obj.get("HourlyRate") or 0
            rate_raw=request.form.get("hourly_rate","").strip()
            if rate_raw:
                try:
                    rate=parse_amount(rate_raw)
                    if rate>0:
                        hourly_rate=rate
                except:
                    pass
            db.execute_query("UPDATE Freelancer SET Description=%s, HourlyRate=%s WHERE FreelancerID=%s", (description, hourly_rate, uid))
        skill_id = request.form.get("skill_id")
        if skill_id and role=="Freelancer":
            proficiency = request.form.get("proficiency","Intermediate")
            try:
                years = int(request.form.get("years","0") or 0)
            except:
                years = 0
            skill_row = db.fetch_one("SELECT * FROM AISkill WHERE SkillID=%s", (int(skill_id),))
            if skill_row:
                my = session.get("my_skills", [])
                found = False
                for s in my:
                    if s["SkillID"] == int(skill_id):
                        s["ProficiencyLevel"] = proficiency
                        s["YearsExperience"] = years
                        found = True
                if not found:
                    my.append({
                        "SkillID": int(skill_id),
                        "SkillName": skill_row["SkillName"],
                        "SkillCategory": skill_row["SkillCategory"],
                        "ProficiencyLevel": proficiency,
                        "YearsExperience": years
                    })
                session["my_skills"] = my
                session.modified = True
                flash("Profile + Skill saved successfully!")
                return redirect(url_for("profile"))
        flash("Profile updated successfully!")
        return redirect(url_for("profile"))
    return render_template("profile.html", user=user_obj, role=role, skills=all_skills, all_skills=all_skills, ai_skills=all_skills, my_skills=my_skills)

# ---------------- AUTH ----------------

@app.route("/register", methods=["GET","POST"])
def register():
    if request.method=="POST":
        first=request.form.get("first_name","").strip(); last=request.form.get("last_name","").strip()
        email=request.form.get("email","").strip().lower(); password=request.form.get("password",""); role=request.form.get("role","")
        phone=request.form.get("phone","").strip(); street=request.form.get("street","").strip()
        city=request.form.get("city","").strip(); district=request.form.get("district","").strip(); postal=request.form.get("postal_code","").strip()
        if not first or not last or not email or not password or role not in ("Client","Freelancer"):
            flash("Please fill all fields correctly."); return render_template("register.html")
        table="Client" if role=="Client" else "Freelancer"; id_col="ClientID" if role=="Client" else "FreelancerID"
        if db.fetch_one(f"SELECT {id_col} FROM {table} WHERE Email=%s", (email,)):
            flash("Email already registered."); return render_template("register.html")
        hashed=generate_password_hash(password)
        if role=="Client":
            db.execute_query("INSERT INTO Client (FirstName, LastName, Email, PasswordHash, Phone, Street, City, District, PostalCode) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", (first,last,email,hashed,phone,street,city,district,postal))
        else:
            db.execute_query("INSERT INTO Freelancer (FirstName, LastName, Email, PasswordHash, Phone, Description, HourlyRate, Street, City, District, PostalCode) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", (first,last,email,hashed,phone,"",0,street,city,district,postal))
        flash("Registration successful! Please login."); return redirect(url_for("login"))
    return render_template("register.html")

@app.route("/login", methods=["GET","POST"])
def login():
    if request.method=="POST":
        email=request.form.get("email","").strip().lower(); password=request.form.get("password",""); role=request.form.get("role","")
        if role not in ("Client","Freelancer"):
            flash("Please select a role."); return render_template("login.html")
        table="Client" if role=="Client" else "Freelancer"; id_col="ClientID" if role=="Client" else "FreelancerID"
        user=db.fetch_one(f"SELECT * FROM {table} WHERE Email=%s", (email,))
        stored = user.get("PasswordHash") if user else None
        if not user or not stored or not check_password_hash(stored, password):
            flash("Invalid email or password."); return render_template("login.html")
        session["user_id"]=user[id_col]; session["role"]=role; session["user"]=f"{user['FirstName']} {user['LastName']}"
        flash("Login successful!"); return redirect(url_for("dashboard"))
    return render_template("login.html")

@app.route("/logout")
def logout():
    session.clear(); flash("Logged out successfully."); return redirect(url_for("index"))

if __name__=="__main__":
    app.run(debug=True)