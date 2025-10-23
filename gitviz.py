import ctypes
import datetime
import io
import queue
import time
from collections import defaultdict
from pathlib import Path
from dataclasses import dataclass
from queue import Queue
from typing import Dict, List, Optional

import nelsie
import pygraphviz
import watchdog
import sdl2
import sdl2.ext
from nelsie import Box, Oval, Rect, Stroke, TextStyle
from sdl2.ext import Renderer
from PIL import Image

from watchdog.events import FileSystemEvent
from watchdog.observers import Observer

import git

DEFAULT_WIDTH = 1270
DEFAULT_HEIGHT = 768


@dataclass
class Commit:
    sha: str
    message: str
    date: datetime.datetime
    parents: List["Commit"]


@dataclass
class Index:
    added: List[str]
    modified: List[str]
    deleted: List[str]


@dataclass
class Branch:
    name: str
    sha: str


@dataclass
class File:
    path: str
    content: str


@dataclass
class RepoState:
    untracked_files: List[str]
    staged_changes: Index
    unstaged_changes: Index
    commits: List[Commit]
    active_branch: Optional[str]
    branches: List[Branch]
    head_files: List[File]


def get_repo_state(repo: git.Repo) -> RepoState:
    commit_map = {}

    commits = []

    def recurse_commit(commit: git.Commit):
        if commit.hexsha in commit_map:
            return commit_map[commit.hexsha]

        for parent in commit.parents:
            recurse_commit(parent)

        commit = Commit(
            sha=commit.hexsha,
            message=commit.message,
            date=commit.authored_datetime,
            parents=list(commit_map[c.hexsha] for c in commit.parents),
        )
        commit_map[commit.sha] = commit
        return commit

    for obj in repo.iter_commits("--all"):
        commit = recurse_commit(obj)
        commits.append(commit)

    commits = list(reversed(commits))

    branches = []
    for branch in repo.branches:
        branches.append(Branch(
            name=branch.name,
            sha=branch.commit.hexsha
        ))

    try:
        active_branch = repo.active_branch.name
    except:
        with open(Path(repo.git_dir) / "HEAD") as f:
            active_branch = f.read().strip()

    return RepoState(
        untracked_files=sorted(repo.untracked_files),
        staged_changes=get_staged_changes(repo),
        unstaged_changes=get_unstaged_changes(repo),
        commits=commits,
        active_branch=active_branch,
        branches=sorted(branches, key=lambda b: b.name),
        head_files=get_head_files(repo)
    )


def get_unstaged_changes(repo: git.Repo) -> Index:
    diff_unstaged = repo.index.diff(None)

    added = []
    modified = []
    deleted = []

    for item in diff_unstaged:
        if item.change_type == "A":
            added.append(item.a_path)
        elif item.change_type in ("M", "R"):
            modified.append(item.a_path)
        elif item.change_type == "D":
            deleted.append(item.a_path)

    return Index(added=added, modified=modified, deleted=deleted)


def get_staged_changes(repo: git.Repo) -> Index:
    has_commit = True
    try:
        repo.iter_commits()
    except:
        has_commit = False

    index = repo.index
    if not has_commit:
        # special empty tree
        diff_staged = index.diff(repo.tree("4b825dc642cb6eb9a060e54bf8d69288fbee4904"))
    else:
        try:
            diff_staged = index.diff("HEAD")
        except git.exc.BadName:
            diff_staged = index.diff(None)

    added = []
    modified = []
    deleted = []

    for item in diff_staged:
        if item.change_type == "D":
            added.append(item.a_path)
        elif item.change_type in ("M", "R"):
            modified.append(item.a_path)
        elif item.change_type == "A":
            deleted.append(item.a_path)

    return Index(added=added, modified=modified, deleted=deleted)


def get_head_files(repo: git.Repo) -> List[File]:
    """Get all files in the latest commit."""
    try:
        latest_commit = repo.head.commit
        files = []
        for item in latest_commit.tree.traverse():
            if item.type == 'blob':
                files.append(File(path=item.path, content=item.data_stream.read().decode("utf8")))
        return files
    except:
        return []


# https://git-school.github.io/visualizing-git
def build_commit_graph(state: RepoState) -> pygraphviz.AGraph:
    g = pygraphviz.AGraph(directed=True)

    commit_ids = {}
    for commit in sorted(state.commits, key=lambda c: c.date):
        commit_ids[commit.sha] = f"commit-{str(len(commit_ids))}"

    for commit in state.commits:
        g.add_node(commit_ids[commit.sha], label=commit.message)

    for commit in state.commits:
        for parent in commit.parents:
            g.add_edge(commit_ids[commit.sha], commit_ids[parent.sha])

    g.layout("dot")
    # return g.draw(path=None, format="png")
    return g


def render_state(state: RepoState, width: int, height: int) -> Image.Image:
    deck = nelsie.SlideDeck(width=width, height=height)
    slide = deck.new_slide(debug_layout=False)
    slide.update_style("default", TextStyle(size=20))
    style_header = TextStyle(size=18, bold=True)
    style_added = TextStyle(color="green")
    style_deleted = TextStyle(color="red")
    style_modified = TextStyle(color="blue")

    def divider(parent: Box):
        parent.box(width=3, height=height, bg_color="black", m_left=20, m_right=20)

    def render_index(parent: Box, index: Index):
        wrapper = parent.box(align_items="start")
        wrapper.update_style("default", TextStyle(font="monospace"))
        for item in sorted(index.added):
            wrapper.text(f"+ {item}", style=style_added)
        for item in sorted(index.deleted):
            wrapper.text(f"- {item}", style=style_deleted)
        for item in sorted(index.modified):
            wrapper.text(f"m {item}", style=style_modified)

    row = slide.box(row=True, align_items="start", p_left=50, y=0, x=0, flex_grow=1)

    untracked = row.box()
    untracked.text("Untracked", p_bottom=50, style=style_header)
    for file in state.untracked_files:
        untracked.text(file)

    divider(row)
    unstaged = row.box()
    unstaged.text("Unstaged", p_bottom=50, style=style_header)
    render_index(unstaged, state.unstaged_changes)

    divider(row)
    staged = row.box()
    staged.text("Staged/index", p_bottom=50, style=style_header)
    render_index(staged, state.staged_changes)

    divider(row)
    working_tree = row.box()
    working_tree.text("Working tree", p_bottom=50, style=style_header)
    wrapper = working_tree.box(align_items="start")
    wrapper.update_style("default", TextStyle(font="monospace"))
    head_files = [f.path for f in state.head_files]
    for item in sorted(head_files):
        wrapper.text(f"{item}")

    divider(row)
    graph = row.box(flex_grow=1)
    graph.text(f"Commit graph (HEAD = {state.active_branch})", p_bottom=50, style=style_header)
    graph_box = graph.box()

    import seaborn as sns
    palette = sns.color_palette(None, 20).as_hex()

    g = pygraphviz.AGraph(directed=True)

    commit_ids = {}
    commit_colors = {}
    commit_index = {}
    color_counter = 0
    for commit in sorted(state.commits, key=lambda c: c.date):
        commit_index[commit.sha] = str(len(commit_ids))
        commit_ids[commit.sha] = f"commit-{str(len(commit_ids))}"
        commit_colors[commit.sha] = palette[color_counter % len(palette)]
        color_counter += 1
    commit_ids_reversed = {v: k for (k, v) in commit_ids.items()}

    for commit in state.commits:
        g.add_node(commit_ids[commit.sha], label=commit.message)

    for commit in state.commits:
        for parent in commit.parents:
            g.add_edge(commit_ids[commit.sha], commit_ids[parent.sha])

    g.layout("dot")

    commit_positions = {}
    for node in g.nodes():
        sha = commit_ids_reversed[str(node)]
        commit_positions[sha] = tuple(float(v) for v in node.attr["pos"].split(","))

    min_x = min(v[0] for v in commit_positions.values()) if len(commit_positions) > 0 else 0
    max_y = max(v[1] for v in commit_positions.values()) if len(commit_positions) > 0 else 0

    commit_dim = 50
    commit_boxes = {}
    for commit in state.commits:
        (x, y) = commit_positions[commit.sha]
        y = max_y - y
        x = x - min_x
        x *= 2
        y *= 1.3
        box = graph_box.box(x=x, y=y, width=commit_dim, height=commit_dim, p_right=10, p_left=10,
                            p_top=10, p_bottom=10)
        offset = 4
        box.text(commit.sha[:4], TextStyle(color="white", bold=True, size=14),
                 align="center",
                 x=box.x(0.5) - offset - 12, y=box.y(0.5) - offset - 6, z_level=2)
        circle = Oval(box.p(0, 0), box.p(1, 1), fill_color=commit_colors[commit.sha])
        box.add(circle)
        box.box(x=-25).text(commit.message, style=TextStyle(color="black"),
                            m_top=commit_dim + 20)
        commit_boxes[commit.sha] = box

    for commit in state.commits:
        start_box: nelsie.Box = commit_boxes[commit.sha]
        for parent in commit.parents:
            end_box = commit_boxes[parent.sha]
            arrow = nelsie.Arrow()
            path = nelsie.Path(
                stroke=Stroke(color="black", width=4),
                arrow_end=arrow,
                z_level=-1
            )
            (
                path.move_to(start_box.p(0.5, 0.5))
                .line_to(end_box.p(0.5, 0.5))
            )
            graph_box.add(path)

    branch_color = {
        "HEAD": "green"
    }
    branches = state.branches
    if state.active_branch is not None:
        found_branches = [b for b in state.branches if b.name == state.active_branch]
        if len(found_branches) > 0:
            branches.append(Branch(name="HEAD", sha=found_branches[0].sha))
        else:
            branches.append(Branch(name="HEAD", sha=state.active_branch))

    branches_x_offset = {}
    try:
        for branch in state.branches:
            start_box: nelsie.Box = commit_boxes[branch.sha]
            branch_box = graph_box.box(
                x=start_box.x(1.0) + branches_x_offset.get(branch.sha, 0) + 20,
                y=start_box.y(0.5) - 10)
            branch_box.text(branch.name)
            branch_box.add(Rect(branch_box.p(-0.05, -0.05), branch_box.p(1.05, 1.05), stroke=Stroke(
                color=branch_color.get(branch.name, "black"),
                width=2
            )))

            width = branch_box.width() + 20
            if branch.sha in branches_x_offset:
                branches_x_offset[branch.sha] += width
            else:
                branches_x_offset[branch.sha] = width
    except:
        pass

    rendered = deck.render(path=None, format="png")[0]
    return Image.open(io.BytesIO(rendered))


class EventHandler(watchdog.events.FileSystemEventHandler):
    def __init__(self, queue: Queue):
        self.queue = queue

    def on_modified(self, event: FileSystemEvent):
        if event.is_directory:
            return

        self.queue.put(True)


def run_app(repo: git.Repo, event_queue: Queue):
    sdl2.ext.init()

    window = sdl2.ext.Window("Git visualization", size=(DEFAULT_WIDTH, DEFAULT_HEIGHT),
                             flags=sdl2.SDL_WINDOW_ALWAYS_ON_TOP | sdl2.SDL_WINDOW_RESIZABLE)
    window.show()

    width = DEFAULT_WIDTH
    height = DEFAULT_HEIGHT

    renderer = Renderer(window)

    def render_git_img() -> sdl2.ext.Texture:
        pil_img = render_state(get_repo_state(repo), width, height)
        surface = sdl2.ext.image.pillow_to_surface(pil_img, as_argb=False)
        texture = sdl2.ext.Texture(renderer, surface)
        return texture

    running = True
    should_update = False
    git_img = render_git_img()
    last_update_at = time.time()
    min_refresh_time = 0.5

    while running:
        events = sdl2.ext.get_events()
        for event in events:
            if event.type == sdl2.SDL_QUIT:
                running = False
            elif event.type == sdl2.SDL_KEYDOWN and event.key.keysym.sym == sdl2.SDLK_q:
                running = False
            elif event.type == sdl2.SDL_WINDOWEVENT and event.window.event == sdl2.SDL_WINDOWEVENT_RESIZED:
                width = event.window.data1
                height = event.window.data2
                renderer.logical_size = (width, height)
                git_img = render_git_img()

        try:
            while True:
                event_queue.get_nowait()
                should_update = True
        except queue.Empty:
            pass

        if should_update and (time.time() - last_update_at) > min_refresh_time:
            # change state image
            print("Refreshing")
            should_update = False
            git_img = render_git_img()
            last_update_at = time.time()

        renderer.copy(git_img)

        renderer.present()
        sdl2.SDL_Delay(30)

    sdl2.ext.quit()


if __name__ == "__main__":
    import sys

    path = sys.argv[1] if len(sys.argv) > 1 else "testrepo"
    path = Path(path)
    repo = git.Repo(path)

    event_queue = queue.Queue()

    print(f"Observing {path}")

    handler = EventHandler(event_queue)

    observer = Observer()
    observer.schedule(handler, path, recursive=True)
    observer.start()

    try:
        run_app(repo, event_queue)
    except KeyboardInterrupt:
        print("Interrupting")
    observer.stop()
    observer.join()
