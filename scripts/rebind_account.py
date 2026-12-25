"""兼容旧命令；容器内使用 python -m app.account_recovery，先独立核实归属。"""
from app.account_recovery import main


if __name__ == "__main__":
    main()
