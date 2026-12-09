#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ci_test - Build all Dockerfiles -*- python -*-
#
# This source file is part of the Swift.org open source project
#
# Copyright (c) 2024 Apple Inc. and the Swift project authors
# Licensed under Apache License v2.0 with Runtime Library Exception
#
# See https://swift.org/LICENSE.txt for license information
# See https://swift.org/CONTRIBUTORS.txt for the list of Swift project authors


from __future__ import absolute_import, print_function, unicode_literals

import urllib.request
import json
import subprocess
import shlex
import sys
import os
import argparse


def run_command(cmd, log_file=None):
    if isinstance(cmd, str):
        cmd = shlex.split(cmd)
    print("Running: {}".format(shlex.join(cmd)))
    sys.stdout.flush()
    if log_file:
        file = open(log_file, "w")
    else:
        file = None
    try:
        p = subprocess.Popen(cmd, stdout=file, stderr=file)
        (output, err) = p.communicate()
        return p.wait()
    finally:
        # Windows does not allow renaming files that are still open.
        if file:
            file.close()


def is_windows_dockerfile(filename, windows_version):
    components = [c.lower() for c in filename.split("/")]
    if "windows" not in components:
        return False
    # Smoke test images require build arguments and local build context
    # (installer and entry point) that are not available in CI.
    if "smoketest" in components:
        return False
    # Windows containers using process isolation must match the host OS
    # version, so only build the images for the runner's Windows version.
    return windows_version.lower() in components


# Windows containers using process isolation must match the host OS version,
# so each Windows version is built on a runner with a matching OS.
WINDOWS_RUNNERS = {
    "LTSC2022": "windows-2022",
    "LTSC2025": "windows-2025",
}


def get_changed_files():
    """Return the files changed in the pull request, using the GitHub API."""
    GITHUB_API_URL = "https://api.github.com"
    url = "{}/repos/{}/pulls/{}/files".format(GITHUB_API_URL,
                                              os.environ['ghprbGhRepository'],
                                              os.environ['ghprbPullId'])
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = "Bearer {}".format(token)

    files = []
    page = 1
    while True:
        request = urllib.request.Request("{}?per_page=100&page={}".format(url, page),
                                         headers=headers)
        with urllib.request.urlopen(request) as response:
            data = json.load(response)
        files.extend(data)
        for file_info in data:
            print(file_info['filename'], file=sys.stderr)
        if len(data) < 100:
            return files
        page += 1


def get_dockerfiles(windows_version=None, changed_files=None):
    dockerfiles = []
    if changed_files is None:
        changed_files = get_changed_files()

    for file_info in changed_files:
        filename = file_info['filename']
        if file_info['status'] == 'removed':
            continue
        if "Dockerfile" not in filename:
            continue
        if windows_version:
            if is_windows_dockerfile(filename, windows_version):
                dockerfiles.append(filename)
        elif not "windows" in filename:
            dockerfiles.append(filename)
    return dockerfiles


def artifact_name(dockerfile):
    """Name for the uploaded build log; artifact names may not contain '/'."""
    return dockerfile.replace("/", "_")


def get_matrix():
    """Build the GitHub Actions job matrices for the changed Dockerfiles.

    Each Dockerfile gets its own job, so that every image shows up as its
    own check on the pull request.
    """
    changed_files = get_changed_files()
    linux = [{"dockerfile": dockerfile, "artifact": artifact_name(dockerfile)}
             for dockerfile in get_dockerfiles(changed_files=changed_files)]
    windows = []
    for windows_version, runner in WINDOWS_RUNNERS.items():
        for dockerfile in get_dockerfiles(windows_version, changed_files):
            windows.append({
                "dockerfile": dockerfile,
                "artifact": artifact_name(dockerfile),
                "windows-version": windows_version,
                "runner": runner,
            })
    return {"linux": linux, "windows": windows}


def print_results(results):
    sorted(results.items(), key=lambda x: x[1])
    print("=======================")
    for dockerfile in results:
        print("{}: {}".format(dockerfile, results[dockerfile]))
    print("=======================")


def parse_args():
    parser = argparse.ArgumentParser(description="Build the Dockerfiles changed in a pull request.")
    parser.add_argument("dockerfiles", nargs="*", metavar="DOCKERFILE",
                        help="Dockerfiles to build; by default, the Dockerfiles changed "
                             "in the pull request are built")
    parser.add_argument("--windows", metavar="VERSION",
                        help="build the Windows Dockerfiles for the given Windows version "
                             "(e.g. LTSC2022) instead of the Linux Dockerfiles")
    parser.add_argument("--matrix", action="store_true",
                        help="print the GitHub Actions job matrices (as JSON) for the "
                             "Dockerfiles changed in the pull request, instead of building")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.matrix:
        print(json.dumps(get_matrix()))
        return 0

    print("--- Running Docker Tests ---")
    results = {}
    suite_status = True
    dockerfiles = args.dockerfiles or get_dockerfiles(args.windows)
    root_dir = os.path.dirname(os.path.realpath(__file__))
    for dockerfile in dockerfiles:
        # Make sure everything is relative
        dockerfile = os.path.relpath(os.path.realpath(dockerfile), root_dir)
        # Use forward slashes on Windows too, so that the image and log
        # file names below are derived the same way on every platform.
        dockerfile = dockerfile.replace(os.sep, "/")

        docker_dir = "."

        print("Testing {}".format(dockerfile))
        sys.stdout.flush()
        image_name = dockerfile.replace("/", "_").replace("-", "_").lower()
        log_file = f'{dockerfile.replace("/", "_")}.log'
        cmd = [
            'docker', 'build', '--no-cache=true',
            '-f', dockerfile,
            '-t', image_name,
            docker_dir
        ]
        if "buildx" in dockerfile:
            # if "buildx" is part of the path, we want to use the new buildx build system and build
            # for both amd64 and arm64.
            run_command("docker buildx create --use", log_file=log_file)
            run_command("docker buildx inspect --bootstrap", log_file=log_file)

            cmd = [
                'docker', 'buildx', 'build',
                '--platform', 'linux/arm64,linux/amd64',
                '--no-cache=true',
                '-f', dockerfile,
                '-t', image_name,
                docker_dir
            ]
            clean_command = f"docker buildx prune -af"
        else:
            clean_command = f"docker image rm {image_name}"

        status = run_command(cmd, log_file=log_file)
        results[dockerfile] = status
        if status != 0:
            suite_status = False
            results[dockerfile] = "FAILED"
            # Show the end of the build log so failures are visible in the
            # CI output without downloading the log artifacts.
            with open(log_file, errors="replace") as file:
                print("".join(file.readlines()[-100:]))
        else:
            results[dockerfile] = "PASSED"

        os.replace(log_file, results[dockerfile] + log_file)
        print("[{}] - {}".format(results[dockerfile], dockerfile))
        sys.stdout.flush()
        run_command(clean_command)
    run_command("docker image prune -f")

    for dockerfile in dockerfiles:
        if results[dockerfile] == "FAILED":
            print("[{}] - {}".format(results[dockerfile], dockerfile))

    if suite_status == False:
        sys.exit(1)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(1)
