import os
import random

import mysql.connector
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash

load_dotenv()


def db_config():
    return {
        "host": os.environ.get("MYSQL_HOST", "localhost"),
        "user": os.environ.get("MYSQL_USER", "root"),
        "password": os.environ.get("MYSQL_PASSWORD", ""),
        "database": os.environ.get("MYSQL_DATABASE", "nestlink"),
    }


db = mysql.connector.connect(**db_config())
cursor = db.cursor()

for ddl in (
    "ALTER TABLE profiles ADD COLUMN profession VARCHAR(120) NULL",
    "ALTER TABLE profiles ADD COLUMN work_mode VARCHAR(40) NULL",
    "ALTER TABLE profiles ADD COLUMN smoking VARCHAR(20) NULL",
    "ALTER TABLE profiles ADD COLUMN pets VARCHAR(20) NULL",
    "ALTER TABLE profiles ADD COLUMN food_preference VARCHAR(30) NULL",
    "ALTER TABLE profiles ADD COLUMN noise_tolerance VARCHAR(20) NULL",
    "ALTER TABLE profiles ADD COLUMN move_in_month VARCHAR(20) NULL",
    "ALTER TABLE profiles ADD COLUMN govt_id_type VARCHAR(30) NULL",
    "ALTER TABLE profiles ADD COLUMN govt_id_number VARCHAR(80) NULL",
    "ALTER TABLE profiles ADD COLUMN id_verified TINYINT(1) NOT NULL DEFAULT 0",
    "ALTER TABLE profiles ADD COLUMN parent_name VARCHAR(120) NULL",
    "ALTER TABLE profiles ADD COLUMN parent_phone VARCHAR(30) NULL",
):
    try:
        cursor.execute(ddl)
    except mysql.connector.Error:
        pass

cursor.execute(
    """
    CREATE TABLE IF NOT EXISTS connection_requests (
        id INT AUTO_INCREMENT PRIMARY KEY,
        requester_id INT NOT NULL,
        recipient_id INT NOT NULL,
        status VARCHAR(20) NOT NULL DEFAULT 'pending',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        responded_at TIMESTAMP NULL DEFAULT NULL,
        UNIQUE KEY uniq_connection_pair (requester_id, recipient_id)
    )
    """
)
cursor.execute(
    """
    CREATE TABLE IF NOT EXISTS parent_notifications (
        id INT AUTO_INCREMENT PRIMARY KEY,
        connection_id INT NOT NULL,
        sender_user_id INT NOT NULL,
        recipient_user_id INT NOT NULL,
        parent_name VARCHAR(120) NOT NULL,
        parent_phone VARCHAR(30) NOT NULL,
        message TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """
)
db.commit()

names = [
    "Rahul",
    "Kiran",
    "Anjali",
    "Arjun",
    "Sneha",
    "Vikram",
    "Priya",
    "Amit",
    "Neha",
    "Rohit",
    "Pooja",
    "Varun",
]

cities = ["Chennai", "Bangalore", "Hyderabad", "Mumbai"]

sleep_options = ["Early sleeper", "Night owl"]

clean_options = ["Messy", "Average", "Very Clean"]
work_modes = ["Student", "Remote", "Hybrid", "On-site"]
food_preferences = ["Vegetarian", "Eggetarian", "Non-vegetarian"]
yes_no_maybe = ["No", "Sometimes", "Yes"]
noise_options = ["Quiet", "Balanced", "Social"]
move_in_options = ["Immediately", "Within 2 weeks", "Next month", "Flexible"]
govt_id_types = ["Aadhaar", "PAN", "Passport", "Driving Licence", "Voter ID"]
professions = [
    "Doctor",
    "Engineer",
    "Designer",
    "Teacher",
    "Lawyer",
    "Analyst",
    "Nurse",
    "Developer",
]

# Fill profession for old rows created before profession existed
cursor.execute(
    """
    UPDATE profiles
    SET profession = ELT(1 + FLOOR(RAND() * 8),
      'Doctor','Engineer','Designer','Teacher',
      'Lawyer','Analyst','Nurse','Developer')
    WHERE profession IS NULL OR TRIM(COALESCE(profession, '')) = ''
    """
)
db.commit()

for i in range(50):
    name = random.choice(names) + str(i)
    email = f"user{i}_{random.randint(1000, 9999)}@test.com"
    password_hash = generate_password_hash("12345678")

    cursor.execute(
        "INSERT INTO users (name, email, password) VALUES (%s, %s, %s)",
        (name, email, password_hash),
    )
    db.commit()

    user_id = cursor.lastrowid

    age = random.randint(20, 30)
    city = random.choice(cities)
    budget = random.randint(6000, 15000)
    sleep = random.choice(sleep_options)
    clean = random.choice(clean_options)
    profession = random.choice(professions)
    work_mode = random.choice(work_modes)
    smoking = random.choice(yes_no_maybe)
    pets = random.choice(yes_no_maybe)
    food_preference = random.choice(food_preferences)
    noise_tolerance = random.choice(noise_options)
    move_in_month = random.choice(move_in_options)
    govt_id_type = random.choice(govt_id_types)
    govt_id_number = f"{govt_id_type[:3].upper()}{random.randint(100000, 999999)}"
    parent_name = f"Parent of {name}"
    parent_phone = f"+9198{random.randint(10000000, 99999999)}"

    cursor.execute(
        """
        INSERT INTO profiles (
            user_id, age, city, budget, sleep_time, cleanliness, profession,
            work_mode, smoking, pets, food_preference, noise_tolerance, move_in_month,
            govt_id_type, govt_id_number, id_verified, parent_name, parent_phone
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            user_id,
            age,
            city,
            budget,
            sleep,
            clean,
            profession,
            work_mode,
            smoking,
            pets,
            food_preference,
            noise_tolerance,
            move_in_month,
            govt_id_type,
            govt_id_number,
            1,
            parent_name,
            parent_phone,
        ),
    )

    db.commit()

cursor.execute("SELECT id FROM users ORDER BY id DESC LIMIT 2")
latest_ids = [row[0] for row in cursor.fetchall()]
if len(latest_ids) == 2:
    requester_id, recipient_id = latest_ids[1], latest_ids[0]
    cursor.execute(
        """
        INSERT INTO connection_requests (requester_id, recipient_id, status, responded_at)
        VALUES (%s, %s, 'accepted', NOW())
        ON DUPLICATE KEY UPDATE status='accepted', responded_at=NOW()
        """,
        (requester_id, recipient_id),
    )
    db.commit()
    connection_id = cursor.lastrowid
    if not connection_id:
        cursor.execute(
            """
            SELECT id FROM connection_requests
            WHERE requester_id=%s AND recipient_id=%s
            """,
            (requester_id, recipient_id),
        )
        connection_id = cursor.fetchone()[0]

    cursor.execute(
        """
        SELECT u.name, p.city, p.budget, p.profession, p.parent_name, p.parent_phone, p.id_verified
        FROM users u
        JOIN profiles p ON p.user_id = u.id
        WHERE u.id IN (%s, %s)
        ORDER BY FIELD(u.id, %s, %s)
        """,
        (requester_id, recipient_id, requester_id, recipient_id),
    )
    requester, recipient = cursor.fetchall()
    notifications = [
        (
            connection_id,
            requester_id,
            recipient_id,
            requester[4],
            requester[5],
            f"{requester[0]} has connected with {recipient[0]} on NestLink. {recipient[0]} lives in {recipient[1]}, has a monthly budget around Rs {recipient[2]}, works as {recipient[3]}, and is marked as {'verified' if recipient[6] else 'not yet verified'}.",
        ),
        (
            connection_id,
            recipient_id,
            requester_id,
            recipient[4],
            recipient[5],
            f"{recipient[0]} has connected with {requester[0]} on NestLink. {requester[0]} lives in {requester[1]}, has a monthly budget around Rs {requester[2]}, works as {requester[3]}, and is marked as {'verified' if requester[6] else 'not yet verified'}.",
        ),
    ]
    cursor.execute("DELETE FROM parent_notifications WHERE connection_id=%s", (connection_id,))
    cursor.executemany(
        """
        INSERT INTO parent_notifications (
            connection_id, sender_user_id, recipient_user_id, parent_name, parent_phone, message
        ) VALUES (%s, %s, %s, %s, %s, %s)
        """,
        notifications,
    )
    db.commit()

cursor.close()
db.close()
print("50 users + verified profiles added successfully, with one accepted family-sharing connection example (password for all: 12345678).")
