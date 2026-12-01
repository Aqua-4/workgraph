from fastapi.testclient import TestClient

from api.app import app, jinja_env
from services.reporting import GoalDrift


def test_goals_page_renders_goal_overview() -> None:
    client = TestClient(app)

    response = client.get("/goals")

    assert response.status_code == 200
    body = response.text.lower()
    assert "goals" in body or "goal allocation" in body


def test_goal_comparisons_support_mixed_units() -> None:
    goals = [
        GoalDrift("Hours goal", 100, 50, -50, 50, target_hours=4, actual_hours=2),
        GoalDrift("Allocation goal", 40, 30, -10, 25),
    ]
    body = jinja_env.get_template("goals.html").render(
        goals=goals,
        use_hours=True,
        days=7,
        drift_score=30,
        goals_path="goals.yaml",
        dashboard_mode="standalone",
    )

    assert "4.0h" in body
    assert "2.0h" in body
    assert "40.0%" in body
    assert "30.0%" in body
