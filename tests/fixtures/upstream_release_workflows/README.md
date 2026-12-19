# v1.0.6 upstream release workflow fixtures

Exact workflow sources from upstream commit `bfc3c81caa2837c53baa6930c3c9a458b1c0acc0`. They exercise the
imported release contract where the fork does not run the upstream controller.
They are test fixtures, not GitHub Actions workflows. Tests prefer the live
repository workflow if one is restored. The fork's actual CI gate and setup
composite action are checked in place.
