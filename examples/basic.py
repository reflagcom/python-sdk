"""Run with REFLAG_SECRET_KEY set, or REFLAG_OFFLINE=true for a network-free demo."""

from reflag import Client


def main() -> None:
    with Client() as client:
        bound = client.bind({"user": {"id": "example-user"}, "company": {"id": "example-company"}})
        print("Dashboard enabled:", bound.get_flag("new-dashboard"))
        print(
            "Model:", bound.get_flag("model-config", default={"name": "small", "max_tokens": 1000})
        )
        bound.track("dashboard-opened", attributes={"surface": "example"})


if __name__ == "__main__":
    main()
