"""部署任务停止控制：统一维护进行中任务的取消信号、容器清理、node2 进程树终止及自部署辅助容器收尾。"""
import logging
import threading
import time

import httpx

TERMINAL_STATES = ('succeeded', 'failed', 'stopped')
ACTIVE_STATES = ('queued', 'running', 'stopping')
DOCKER_SOCK = '/var/run/docker.sock'

# 在 node2 容器内以非特权构建用户遍历 /proc 收集目标 PID 的完整进程树并终止，绝不触碰 PID 1。
_KILL_NODE2_TREE_SCRIPT = """
pid=$(cat "$1" 2>/dev/null) || exit 0
case "$pid" in ''|*[!0-9]*) exit 0;; esac
[ "$pid" -gt 1 ] || exit 0
targets="$pid"
changed=1
while [ "$changed" -eq 1 ]; do
  changed=0
  for st in /proc/[0-9]*/stat; do
    [ -r "$st" ] || continue
    line=$(cat "$st" 2>/dev/null) || continue
    p=${st#/proc/}
    p=${p%/stat}
    rest=${line##*) }
    set -- $rest
    ppid=$2
    case " $targets " in
      *" $p "*) continue ;;
    esac
    case " $targets " in
      *" $ppid "*) targets="$targets $p"; changed=1 ;;
    esac
  done
done
kill -TERM $targets 2>/dev/null || true
sleep 1
kill -KILL $targets 2>/dev/null || true
"""


class DeployCancelled(Exception):
    """部署任务被用户主动停止时抛出的中止异常。"""

    def __init__(self, message: str = '部署任务已停止'):
        """初始化部署取消异常及提示信息。"""
        super().__init__(message)


class _JobControl:
    """记录单个运行中部署任务的取消事件与待清理资源。"""

    def __init__(self, job_id: int, project: str):
        """初始化单任务控制句柄。"""
        self.job_id = job_id
        self.project = project
        self.stop_event = threading.Event()
        self.containers: set[str] = set()
        self.node2_pid_file: str | None = None


def _docker_client(timeout: float = 30.0) -> httpx.Client:
    """创建通过宿主机 Docker Unix Socket 通信的同步客户端。"""
    transport = httpx.HTTPTransport(uds=DOCKER_SOCK)
    return httpx.Client(transport=transport, base_url='http://docker', trust_env=False, timeout=timeout)


def force_remove_container(container_id: str) -> None:
    """强制停止并移除指定的一次性构建容器，容器已不存在时忽略 404。"""
    try:
        with _docker_client(timeout=30.0) as client:
            resp = client.delete(f'/containers/{container_id}', params={'force': '1', 'v': '1'})
            if resp.status_code not in (204, 404) and resp.is_error:
                logging.warning('强制移除部署容器 %s 返回异常 %s: %s', container_id, resp.status_code, resp.text[:300])
    except Exception:
        logging.exception('强制移除部署容器 %s 失败', container_id)


def kill_node2_process_tree(pid_file: str) -> None:
    """在共享容器 node2 内仅终止指定 PID 文件对应的 npm 进程树，绝不停止 node2 容器本身。"""
    if not pid_file or not pid_file.startswith('/app/.deploy-'):
        return
    try:
        with _docker_client(timeout=30.0) as client:
            config = {
                'User': '65534:65534',
                'Cmd': ['sh', '-c', _KILL_NODE2_TREE_SCRIPT, 'kill-tree', pid_file],
            }
            created = client.post('/containers/node2/exec', json=config)
            if created.status_code == 404:
                return
            created.raise_for_status()
            exec_id = created.json()['Id']
            started = client.post(f'/exec/{exec_id}/start', json={'Detach': False, 'Tty': False})
            if started.is_error and started.status_code != 404:
                logging.warning('终止 node2 构建进程树返回异常 %s: %s', started.status_code, started.text[:300])
    except Exception:
        logging.exception('终止 node2 构建进程树失败（pid_file=%s）', pid_file)


def stop_self_deploy_helper(job_id: int) -> bool:
    """向 apiserver 自部署辅助容器发送 SIGTERM 等待优雅回滚，超时由 Docker 终止；返回辅助容器是否已消失。"""
    name = f'apiserver-self-deploy-{job_id}'
    try:
        with _docker_client(timeout=45.0) as client:
            resp = client.post(f'/containers/{name}/stop', params={'t': '15'})
            if resp.status_code == 404:
                return True
            if resp.is_error and resp.status_code != 304:
                logging.warning('停止自部署辅助容器 %s 返回异常 %s: %s', name, resp.status_code, resp.text[:300])
            for _ in range(15):
                inspect = client.get(f'/containers/{name}/json')
                if inspect.status_code == 404:
                    return True
                if inspect.is_success and not inspect.json().get('State', {}).get('Running'):
                    return True
                time.sleep(1)
    except Exception:
        logging.exception('停止自部署辅助容器 %s 失败', name)
    return False


def finalize_stopping_job_if_needed(job_id: int, project: str, note: str = '') -> bool:
    """若数据库中的任务仍停留在 stopping 状态，则兜底写回 stopped 并释放项目锁。"""
    from .task_scheduler import transaction

    with transaction() as cur:
        cur.execute('SELECT state FROM frontend_deploy_jobs WHERE id=%s FOR UPDATE', (job_id,))
        row = cur.fetchone()
        if not row or row['state'] != 'stopping':
            return False
        if note:
            cur.execute('INSERT INTO frontend_deploy_logs(job_id,line) VALUES(%s,%s)', (job_id, note[:4000]))
        cur.execute(
            "UPDATE frontend_deploy_jobs SET state='stopped',active_project=NULL,finished_at=NOW() WHERE id=%s",
            (job_id,),
        )
        return True


def is_helper_container_running(job_id: int) -> bool | None:
    """检查 apiserver 自部署辅助容器是否仍在运行；Docker 不可访问时返回 None。"""
    name = f'apiserver-self-deploy-{job_id}'
    try:
        with _docker_client(timeout=10.0) as client:
            resp = client.get(f'/containers/{name}/json')
            if resp.status_code == 404:
                return False
            if resp.is_success:
                return bool(resp.json().get('State', {}).get('Running'))
    except Exception:
        logging.debug('检查自部署辅助容器 %s 状态时无法访问 Docker', name)
    return None


class DeployAbortManager:
    """线程安全的部署任务停止协调器，负责登记活动资源并在收到停止指令时触发清理。"""

    def __init__(self):
        """初始化内部锁与任务状态表。"""
        self._lock = threading.Lock()
        self._jobs: dict[int, _JobControl] = {}
        self._pending_aborts: set[int] = set()

    def register_job(self, job_id: int, project: str) -> _JobControl:
        """登记开始执行的部署任务，若在登记前已收到停止请求则立即保留取消信号。"""
        with self._lock:
            ctrl = self._jobs.get(job_id)
            if ctrl is None:
                ctrl = _JobControl(job_id, project)
                self._jobs[job_id] = ctrl
            else:
                ctrl.project = project
            if job_id in self._pending_aborts:
                ctrl.stop_event.set()
            return ctrl

    def unregister_job(self, job_id: int) -> None:
        """任务结束后注销内存控制记录，避免长期驻留。"""
        with self._lock:
            self._jobs.pop(job_id, None)
            self._pending_aborts.discard(job_id)

    def mark_stopping(self, job_id: int, project: str) -> None:
        """同步标记任务进入取消状态，确保在异步清理启动前就阻断后续步骤与新容器登记。"""
        with self._lock:
            self._pending_aborts.add(job_id)
            ctrl = self._jobs.get(job_id)
            if ctrl is not None:
                ctrl.stop_event.set()

    def is_cancelled(self, job_id: int | None) -> bool:
        """判断指定任务是否已收到停止请求。"""
        if job_id is None:
            return False
        with self._lock:
            if job_id in self._pending_aborts:
                return True
            ctrl = self._jobs.get(job_id)
            return bool(ctrl and ctrl.stop_event.is_set())

    def check_cancelled(self, job_id: int | None) -> None:
        """在构建关键节点校验取消信号，已取消时抛出 DeployCancelled。"""
        if self.is_cancelled(job_id):
            raise DeployCancelled('部署任务已停止')

    def add_container(self, job_id: int | None, container_id: str) -> None:
        """登记任务关联的一次性容器；若登记瞬间任务已取消，立即强删容器并抛出中止异常。"""
        if job_id is None:
            return
        cancelled = False
        with self._lock:
            if job_id in self._pending_aborts:
                cancelled = True
            else:
                ctrl = self._jobs.get(job_id)
                if ctrl is not None:
                    if ctrl.stop_event.is_set():
                        cancelled = True
                    else:
                        ctrl.containers.add(container_id)
        if cancelled:
            force_remove_container(container_id)
            raise DeployCancelled('部署任务已停止')

    def remove_container(self, job_id: int | None, container_id: str) -> None:
        """移除已退出的一次性容器登记。"""
        if job_id is None:
            return
        with self._lock:
            ctrl = self._jobs.get(job_id)
            if ctrl is not None:
                ctrl.containers.discard(container_id)

    def set_node2_pid_file(self, job_id: int | None, pid_file: str | None) -> None:
        """记录或清空任务在 node2 容器内的 npm PID 文件路径。"""
        if job_id is None:
            return
        with self._lock:
            ctrl = self._jobs.get(job_id)
            if ctrl is not None:
                ctrl.node2_pid_file = pid_file

    def abort_now(self, job_id: int, project: str) -> None:
        """同步执行任务中止动作：强删登记容器、终止 node2 进程树或停止自部署辅助容器并做兜底收尾。"""
        self.mark_stopping(job_id, project)
        with self._lock:
            ctrl = self._jobs.get(job_id)
            containers = list(ctrl.containers) if ctrl else []
            pid_file = ctrl.node2_pid_file if ctrl else None
            in_process = ctrl is not None

        for cid in containers:
            force_remove_container(cid)

        if pid_file:
            kill_node2_process_tree(pid_file)

        if project == 'apiserver':
            helper_gone = stop_self_deploy_helper(job_id)
            # 当辅助容器已退出（或强杀未写入终态）且当前进程未直接持有该任务时，由停止侧兜底写回 stopped。
            if helper_gone and not self._has_active_job(job_id):
                finalize_stopping_job_if_needed(job_id, project, '自部署辅助容器已停止，任务已标记为 stopped')
        elif not in_process:
            # 异常孤立任务（如进程外部状态残留）：本进程未持有执行上下文，安全兜底释放。
            finalize_stopping_job_if_needed(job_id, project, '未检测到运行中的本地构建上下文，已释放停止中的任务')

    def _has_active_job(self, job_id: int) -> bool:
        """内部检查指定任务当前是否仍在本进程控制表中运行。"""
        with self._lock:
            return job_id in self._jobs

    def trigger_abort(self, job_id: int, project: str) -> threading.Thread:
        """先同步置位取消信号，再在后台守护线程中执行耗时的 Docker/进程树中止操作。"""
        self.mark_stopping(job_id, project)
        worker = threading.Thread(
            target=self.abort_now,
            args=(job_id, project),
            name=f'deploy-stop-{job_id}',
            daemon=True,
        )
        worker.start()
        return worker


ACTIVE_JOBS = DeployAbortManager()
