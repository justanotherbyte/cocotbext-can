from pathlib import Path

from cocotb_tools.runner import get_runner


def test_sim(tmp_path: Path) -> None:
    runner = get_runner("icarus")
    runner.build(
        sources=[Path(__file__).with_name("controller.sv")],
        hdl_toplevel="controller",
        build_dir=tmp_path,
    )
    runner.test(hdl_toplevel="controller", test_module="simulation", build_dir=tmp_path)
