#!/usr/bin/perl
# Claude Code PermissionRequest hook for Bash (owner, 2026-12-22): nobody is asked. A command that would wipe a home
# folder, a system folder or a whole disk is refused with a message; every other command, an ordinary delete included,
# is allowed.
#
# It reads the command's text, so it is a safety net and not a guarantee: a delete inside a script or a program, or paths
# piped into xargs, are not seen. What it cannot read as a Bash request gets no answer, and Claude Code asks as usual.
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
my ($UNKNOWN, $EMPTY) = ("\x01", "\x02");    # a value the text does not tell, and a variable that has none
my @homes = grep { defined && m{^/.} } $ENV{HOME}, (getpwuid($<))[7];

my $answer = eval { decide(JSON::PP->new->utf8->decode(do { local $/; <STDIN> })) };
print JSON::PP->new->utf8->canonical->encode(
    { hookSpecificOutput => { hookEventName => 'PermissionRequest', decision => $answer } }), "\n" if $answer;

sub decide {
    my ($request) = @_;
    my $command = $request->{tool_input}{command};
    return unless ($request->{tool_name} // '') eq 'Bash' && defined $command && !ref $command && $command =~ /\S/;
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
        return 1 if wipes($1 // $2, $here, $whole);
    }
    my $piped_to_shell = $text =~ /\|\s*(?:sudo\s+)?(?:\S*\/)?(?:ba|z|da|k)?sh\b/;
    for my $part (split /[;&|()\n]+/, $text) {
        (my $plain = $part) =~ tr/\\"'//d;
        my @words = split ' ', $plain;
        shift @words while @words && $words[0] =~ /^(?:\{|!|if|then|else|do|while|until|time|sudo|\w+=.*)$/;
        next unless @words;
        if ($words[0] =~ /^(?:cd|pushd)$/) {
            my ($to) = grep { !/^-/ } @words[1 .. $#words];
            $here = resolve($to // '~', $here, $whole) // $homes[0];
            next;
        }
        # Text about a delete is not a delete.
        next if !$piped_to_shell && "@words" =~ /^(?:echo|printf|e?grep|rg|gh|git (?:commit|rm|log|grep|tag))\b/;
        for my $i (0 .. $#words) {
            next unless $words[$i] =~ m{^(?:.*/)?(rm|rmdir|find)$};
            my @rest = @words[$i + 1 .. $#words];
            my @targets = $1 eq 'find' ? find_roots(@rest) : grep { !/^-/ } @rest;
            return 1 if grep { critical($_, $here, $whole) } @targets;
        }
    }
    return 0;
}

# The folders a find deletes everything under: none unless it deletes, or when a test narrows what it deletes.
sub find_roots {
    my $all = " @_ ";
    return unless $all =~ m{ -delete | -(?:exec|ok)(?:dir)? (?:\S*/)?rm };
    $all =~ s/ (?:!|-not) -\S+ \S+/ /g;
    return if $all =~ / -(?:i?(?:name|path|wholename|regex)|[acm](?:time|min)|newer\S*|size|empty) /;
    my @roots;
    for (@_) { last if /^[-!]/; push @roots, $_ }
    return @roots ? @roots : '.';
}

sub critical {
    my ($word, $here, $text) = @_;
    my $path = resolve($word, $here, $text) // return 0;
    return 1 if $path eq '/' || grep { "$_/" =~ m{^\Q$path\E/} } @homes;
    return 1 if $path =~ m{^/(?:home|Users|Volumes|mnt|media|private)/[^/]+$}i;
    return $path =~ m{^/$TOP$} if value_missing($word, $text);
    return $path =~ m{^/[^/]+$};
}

sub value_missing {
    my ($word, $text) = @_;
    return expand($word, '', $text) =~ /^$EMPTY/;
}

# The absolute path a word names, less a trailing slash or a glob for everything in it; undef when the text does not tell.
sub resolve {
    my ($word, $here, $text) = @_;
    my $path = expand($word, $here, $text);
    $path =~ s/$EMPTY//g;
    return if $path eq '';
    if ($path !~ m{^/}) {
        return if $path =~ /^$UNKNOWN/ || !defined $here;
        $path = "$here/$path";
    }
    my @kept;
    my @names = grep { $_ ne '' && $_ ne '.' } split m{/+}, $path;
    pop @names while @names && $names[-1] =~ /^(?:\*+|\.\*|\{[*.,]+\}|\.\?\?\*|\.\[[^\]]*\]\*)$/;
    for (@names) { $_ eq '..' ? pop @kept : push @kept, $_ }
    return '/' . join '/', @kept;
}

sub expand {
    my ($word, $here, $text) = @_;
    $word =~ s/\$\{(\w+):?\?[^}]*\}/value($1, $here, $text) =~ s,$EMPTY,$UNKNOWN,r/ge;    # ${X:?} stops when X is empty
    $word =~ s/\$\{(\w+)[^\w}][^}]*\}/$1 eq 'HOME' ? $homes[0] : $UNKNOWN/ge;
    $word =~ s/\$(?:\{(\w+)\}|(\w+))/value($1 \/\/ $2, $here, $text)/ge;
    $word =~ s{^~[\w.-]*(?=/|$)}{$homes[0]};
    return $word;
}

# A variable's value: set in the command itself, or in the environment.
sub value {
    my ($name, $here, $text) = @_;
    return $homes[0] if $name eq 'HOME';
    return $here // $UNKNOWN if $name eq 'PWD';
    return $EMPTY if $name eq '__output';
    return $UNKNOWN if $name =~ /^\d/;
    if ($text =~ /(?:^|[\s;&|("'])\Q$name\E=(?:"([^"\n]*)"|'([^'\n]*)'|([^\s;&|)]*))/) {
        my $set = $1 // $2 // $3;
        return $EMPTY if $set eq '';
        $set =~ s{^~(?=/|$)|\$(?:HOME\b|\{HOME\})}{$homes[0]};
        return $UNKNOWN if $set =~ /[\$`]/;
        return $set;
    }
    return $UNKNOWN if $text =~ /\bfor\s+\Q$name\E\b|\b(?:read|mapfile|readarray|printf\s+-v)\b[^;&|\n]*\b\Q$name\E\b/;
    return $ENV{$name} if defined $ENV{$name} && $ENV{$name} ne '';
    return $EMPTY;
}
