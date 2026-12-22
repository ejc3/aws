#!/usr/bin/perl
# Claude Code PermissionRequest hook for Bash (owner, 2026-12-22): nobody is asked. An rm, rmdir or find that would delete
# a home folder, a system folder or everything on a disk is refused with a message; every other command, an ordinary
# delete included, is allowed.
#
# It reads the command's text, so it is a safety net and not a guarantee. The contract is a delete spelled out in the
# command: directly, after cd, in a subshell, sh -c or ssh, or through a variable or loop set in the same command. Not
# seen: a delete inside a script or a program, paths piped into xargs, and other tools (dd, mkfs). What it cannot read as
# a Bash request gets no answer, and Claude Code asks as usual.
#
# With permissions bypassed, Claude Code asks only about critical paths, so there any rm that gets here is refused.
#
# scripts/claude-allow-bash-hook.py installs it; scripts/test-claude-allow-bash-hook.py holds the table of commands.
use strict;
use warnings;
use JSON::PP ();

my $REFUSAL = 'Refused without asking the owner: this could delete a whole home folder, a system folder or the disk. '
  . 'Name the exact folder inside a project instead.';
# Top-level names that count under a variable with no value: "$X/usr" would be /usr.
my $TOP = qr/etc|usr|bin|sbin|lib|lib64|var|opt|boot|dev|sys|proc|mnt|srv|tmp|root|home|Users|System|Library|Applications|Volumes|private/;
# Second-level folders that are the system's too, when the delete is recursive.
my $SYSTEM = qr{(?:usr|bin|sbin|lib|lib64|boot|sys|proc|System)/[^/]+|System/Volumes/[^/]+|etc/ssh|var/lib};
my $SHELL = qr{(?:\S*/)?(?:ba|z|da|k|s)?sh};
my ($UNKNOWN, $EMPTY) = ("\x01", "\x02");    # a value the text does not tell, and a variable that has none
my $steps = 5000;    # variables to look up before the rest count as unknown
my @homes = grep { defined && m{^/.} } $ENV{HOME}, (getpwuid($<))[7];

my $answer = eval { decide(JSON::PP->new->utf8->decode(do { local $/; <STDIN> })) };
print JSON::PP->new->utf8->canonical->encode(
    { hookSpecificOutput => { hookEventName => 'PermissionRequest', decision => $answer } }), "\n" if $answer;

sub decide {
    my ($request) = @_;
    my $command = $request->{tool_input}{command};
    return unless ($request->{tool_name} // '') eq 'Bash' && defined $command && !ref $command && $command =~ /\S/;
    # A message is not a command, unless the shell fills it in; and `git rm`, `docker rm` and the like are not rm.
    $command =~ s/(?<=\s)(-m|--message|--body|--title)[ =](?:'[^']*'|"[^"`\$]*")/$1 text/g;
    $command =~ s/\b(?:git|docker|podman|container|image|volume|network|compose|npm|pnpm|yarn|s3)\s+rm\b/tool/g;
    my $bypassed = ($request->{permission_mode} // '') eq 'bypassPermissions';
    my $wipes = $bypassed && $command =~ /(?<![\w.-])rm(?:dir)?(?![\w.-])/ || wipes($command, $request->{cwd});
    return $wipes ? { behavior => 'deny', message => $REFUSAL } : { behavior => 'allow' };
}

# Does any simple command in this text delete a critical path? $here is the directory it starts in; variables are looked
# up in $whole, the command this text is part of.
sub wipes {
    my ($text, $here, $whole) = @_;
    $whole //= $text;
    $text =~ s/\\\n/ /g;
    # What is inside $(...) and `...` is a command of its own, and outside a value the text does not tell.
    while ($text =~ s/\$\(([^()]*)\)|`([^`]*)`/\$__output/) {
        my $inner = $1 // $2;
        return 1 if wipes($inner, $here, $whole);
        $text =~ s/\$__output/\$PWD/ if $inner =~ /^\s*pwd(?:\s+-[LP])?\s*$/;
    }
    $text =~ s{(["'])((?:/|~|\$HOME\b)[^"'\n]*)\1}{ my $path = $2; $path =~ tr/ /_/ unless $path =~ /\b(?:rm|rmdir|find)\b/; $path }ge;
    my $piped_to_shell = $text =~ /\|[^|;\n]*(?<![\w.-])$SHELL(?![\w.-])/;
    my (@outer, @pushed);    # the directories to come back to, after a subshell and at popd
    for my $part (split /([;&|()\n])/, $text) {
        if ($part eq '(') { push @outer, $here; next }
        if ($part eq ')') { $here = pop @outer if @outer; next }
        (my $plain = $part) =~ tr/\\"'//d;
        $plain =~ s/(?:(?<=\s)\d+)?[<>]+\s*[^\s<>]*/ /g;    # redirections
        my @words = split ' ', $plain;
        shift @words while @words && $words[0] =~ /^(?:\{|!|if|then|else|do|while|until|time|sudo|command|builtin|exec|nohup|\w+=.*)$/;
        next unless @words;
        my ($cd) = grep { $words[$_] =~ /^(?:cd|pushd|popd)$/ } 0 .. $#words;
        if (defined $cd && ($cd == 0 || $words[0] =~ /^(?:$SHELL|su|docker|env)$/)) {
            my ($to) = grep { !/^-/ } @words[$cd + 1 .. $#words];
            push @pushed, $here if $words[$cd] eq 'pushd';
            if ($words[$cd] eq 'popd') { $here = pop @pushed if @pushed; next }
            # An empty variable takes cd home; one the text does not tell takes it somewhere unknown.
            ($here) = !defined $to || (expand($to, $here, $whole))[0] eq $EMPTY ? $homes[0] : resolve($to, $here, $whole);
            next;
        }
        # Text about a delete is not a delete.
        next if !$piped_to_shell && "@words" =~ /^(?:echo|printf|e?grep|rg|gh|git (?:commit|log|grep|tag))\b/;
        for my $i (0 .. $#words) {
            next unless $words[$i] =~ m{^(?:.*/)?(rm|rmdir|find)$};
            my @rest = @words[$i + 1 .. $#words];
            my @targets = $1 eq 'find' ? find_roots(@rest) : grep { !/^-/ } @rest;
            my $deep = $1 eq 'find' || grep { /^-\w*[rR]|^--recursive$/ } @rest;
            return 1 if grep { critical($_, $here, $whole, $deep) } @targets;
        }
    }
    return 0;
}

# The folders a find deletes everything under: none unless it deletes, or when a test narrows what it deletes.
sub find_roots {
    shift while @_ && $_[0] =~ /^-(?:[HLP]|O\d?)$/;
    my $all = " @_ ";
    return unless $all =~ m{ -delete | -(?:exec|ok)(?:dir)? .*?(?<![\w.-])rm };
    $all =~ s/ (?:!|-not) -\S+ \S+/ /g;
    $all =~ s/ -(?:i?(?:name|path|wholename) [*.\/?]+|size \+0\w?)(?= )/ /g;    # tests that everything passes
    return if $all =~ / -(?:i?(?:name|path|wholename|regex)|[acm](?:time|min)|newer\S*|size|empty|type [^fd]|xtype|user|group|perm) /;
    my @roots;
    for (@_) { last if /^[-!]/; push @roots, $_ }
    return @roots ? @roots : '.';
}

sub critical {
    my ($word, $here, $whole, $deep) = @_;
    # A path that only exists because a variable is empty counts when its name is a system folder's.
    my $top = (expand($word, '', $whole))[0] =~ /^$EMPTY/ ? $TOP : qr{[^/]+};
    for my $path (resolve($word, $here, $whole)) {
        return 1 if $path eq '/' || grep { "$_/" =~ m{^\Q$path\E/} } @homes;
        return 1 if $path =~ m{^/(?:home|Users|Volumes|mnt|media|private)/[^/]+$}i || $path =~ m{^/$TOP$};
        return 1 if $deep && $path =~ m{^/(?:$top|$SYSTEM)$};
    }
    return 0;
}

# The absolute paths a word can name, less a trailing slash or a glob for everything in it; none the text does not tell.
sub resolve {
    my ($word, $here, $whole) = @_;
    my @paths;
    for my $path (expand($word, $here, $whole)) {
        $path =~ s/$EMPTY//g;
        next if $path eq '';
        if ($path !~ m{^/}) {
            next if $path =~ /^$UNKNOWN/ || !defined $here;
            $path = "$here/$path";
        }
        my @names = grep { $_ ne '' && $_ ne '.' } split m{/+}, $path;
        pop @names while @names && $names[-1] ne '..' && $names[-1] =~ /^(?:[*.,?{}]|\[[^\]]*\])+$/;
        my @kept;
        for (@names) { $_ eq '..' ? pop @kept : push @kept, $_ }
        push @paths, '/' . join '/', @kept;
    }
    return @paths;
}

# What a word can be once its variables have values.
sub expand {
    my ($word, $here, $whole, $depth) = @_;
    $word =~ s{^~[\w.-]*(?=/|$)}{$homes[0]};
    return $word unless $word =~ /^(.*?)\$(?:(\w+)|\{(\w+)(?:(:?[-=?+])([^}]*)|[^}]*)?\})(.*)$/s;
    my ($before, $name, $operator, $fallback, $after) = ($1, $2 // $3, $4 // '', $5 // '', $6);
    return "$before$UNKNOWN$after" if ($depth // 0) > 4 || --$steps < 0;
    my @values = values_of($name, $here, $whole, $depth);
    if ("@values" eq $EMPTY && $operator) {
        # ${X:?} stops when X is empty, and ${X:-Y} is Y.
        @values = $operator =~ /\?/ ? $UNKNOWN : $operator =~ /[-=]/ ? expand($fallback, $here, $whole, ($depth // 0) + 1) : $EMPTY;
    }
    my @words = map { expand("$before$_$after", $here, $whole, ($depth // 0) + 1) } @values;
    return @words > 50 ? @words[0 .. 49] : @words;
}

# A variable's values: every one the command gives it, or else the environment's.
sub values_of {
    my ($name, $here, $whole, $depth) = @_;
    return $homes[0] if $name eq 'HOME';
    return $here // $UNKNOWN if $name eq 'PWD';
    return $UNKNOWN if $name =~ /^\d|^__output$/;
    my @given;
    while ($whole =~ /(?:^|[\s;&|("'])\Q$name\E=(?:"([^"\n]*)"|'([^'\n]*)'|([^\s;&|)]*))/g) { push @given, $1 // $2 // $3 }
    while ($whole =~ /\bfor\s+\Q$name\E\s+in\s+([^;\n]*)/g) { my $list = $1; push @given, $list =~ /[\$`]\(|`/ ? '$(' : split ' ', $list }
    push @given, '$(' if $whole =~ /\b(?:read|mapfile|readarray|printf\s+-v)\b[^;&|\n]*\b\Q$name\E\b/;
    push @given, $1 while $whole =~ /\$\{\Q$name\E:?=([^}]*)\}/g;
    if (!@given) {
        # Tested with [ -n ... ], or a file is sourced that may set it.
        return $UNKNOWN if $whole =~ /\[ -n "?\$\{?\Q$name\E\b/ || $whole =~ /(?:^|[;&|\n(])\s*(?:source|\.)\s+\S/;
        my $set = $ENV{$name} // '';
        return $set eq '' ? $EMPTY : $set;
    }
    my @values = map { tr/"'//d; s/^\$\(pwd\)?$/\$PWD/; /\$\(|`/ ? $UNKNOWN : $_ eq '' ? () : expand($_, $here, $whole, ($depth // 0) + 1) } @given;
    return @values ? @values : $EMPTY;
}
