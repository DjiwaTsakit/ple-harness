# Copyright 2026 DjiwaTsakit (Najibul Asror)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""WebSocket entry point: hands each task to ``harness.solve``.

Run by the evaluator as ``/opt/harness/venv/bin/python {src}/serve.py``.
Listens on ``0.0.0.0:$PORT`` (default 8765 locally).
"""

import harness
import taskbridge

if __name__ == "__main__":
  taskbridge.run(harness.solve)
