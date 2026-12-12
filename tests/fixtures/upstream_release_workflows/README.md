# v0.23.5 upstream release workflow fixtures

Exact workflow sources from upstream commit `a428f5344f777ccafe389c79d5b09384abef1437`. They exercise the
imported release contract where the fork does not run the upstream controller.
They are test fixtures, not GitHub Actions workflows. Tests prefer the live
repository workflow if one is restored. The fork's actual CI gate and setup
composite action are checked in place.
