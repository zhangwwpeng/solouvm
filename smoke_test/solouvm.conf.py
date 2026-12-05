CFG = {
    "pkgs": {"project": {"path": "."}},
    "use": [use("project")],
    "top": "tb_top",
    "simulators": [
        {
            "name": "fake",
            "builtin": "fake",
            "overrides": {
                "build": "bash {root}/demo_build.sh",
                "run": "bash {root}/demo_sim.sh",
            },
        }
    ],
    "job": {
        "pre": 'echo "[job.pre] preparing workdir $(pwd)"',
        "post": 'echo "[job.post] done workdir $(pwd)"',
    },
}
