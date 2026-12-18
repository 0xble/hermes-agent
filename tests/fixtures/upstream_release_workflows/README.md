# v1.0.3 upstream release workflow fixtures

Exact workflow sources from upstream commit `0d1146454c1f98757ec420f14ab480c29dc8367e`. They exercise the
imported release contract where the fork does not run the upstream controller.
They are test fixtures, not GitHub Actions workflows. Tests prefer the live
repository workflow if one is restored. The fork's actual CI gate and setup
composite action are checked in place.
