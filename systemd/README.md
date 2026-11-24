Not installed. With the owner's OK:

    mkdir -p ~/.config/systemd/user && cp systemd/harness-reviewer.* ~/.config/systemd/user/
    systemctl --user daemon-reload && systemctl --user enable --now harness-reviewer.timer
    sudo loginctl enable-linger ubay      # keeps it running while logged out

The runner takes an exclusive lock (work/reviewer.lock), so overlapping passes exit at once.
