import json
from robot import Runner
import os


class Server(Runner):
    def __init__(self, kwargs):
        super().__init__(**kwargs)
        self.data = None
        self.thread = None
        self.status = "closed"

    def run(self, data):
        self.data = data
        self.set_robot(self.data)
        self.send_log("Execution Started")
        try:
            self.kill_leftover_processes()
            self.copy_repo()
            self.run_robot()
        except Exception as e:
            # En app.py esto corre en un ThreadPoolExecutor, que se traga la excepción:
            # sin esto la ejecución se quedaba en "working" para siempre.
            self.send_log(f"Execution error: {e}", "syex")
            self.set_status("fail")
            raise
        finally:
            self.status = "free"

    def kill_leftover_processes(self):
        """
        Si queda vivo algún proceso de una ejecución anterior de este robot (huérfano,
        o de un stop que no llegó a matarlo), lo para antes de recrear el venv.
        Si no se puede, falla con un mensaje claro en vez de "Permission denied".
        """
        leftovers = self.robot_folder_processes()
        if not leftovers:
            return
        self.send_log(f"Quedaban {len(leftovers)} procesos de una ejecución anterior en "
                      f"{self.robot_folder} (pid {', '.join(str(p.pid) for p in leftovers)}); se paran antes de empezar")
        alive = self._kill_processes(leftovers)
        if alive:
            raise RuntimeError("No se han podido parar los procesos de la ejecución anterior: pid "
                               + ", ".join(str(p.pid) for p in alive))

    def pause(self):
        self.status = "paused"
        try:
            self.pause_execution()
        except:
            print("Unable to pause execution.")

    def resume(self):
        self.status = "running"
        try:
            self.resume_execution()
        except:
            print("Unable to pause resume.")

    def stop(self):
        """
        Para la ejecución en curso. Devuelve la lista de procesos que siguen vivos;
        no se traga los errores, para que /stop no conteste OK si no ha parado nada.
        """
        alive = self.stop_execution()
        if not alive:
            self.status = "free"
        return alive
